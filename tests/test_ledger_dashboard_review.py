"""Dashboard review and explicit approval; local synthetic journals only."""
import json
import sqlite3
from contextlib import closing
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import unquote

from chat import app
from app.erpnext import poc
from app.ledgermind import batches, dashboard, execution, workflow
from tests.test_ledger_batches import candidate


class DashboardReviewTests(unittest.TestCase):
    headers = {'X-Local-Chat': '1'}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'instance'
        self.enterContext(patch.object(dashboard, 'INSTANCE_DIRECTORY', self.root))
        self.enterContext(patch.object(dashboard, '_review_previews', {}))
        self.enterContext(patch.dict('os.environ', dict(ERPNEXT_LOCAL_POC='1',
            LEDGERMIND_ADJUSTMENT_ACCOUNT='Adjustment', LEDGERMIND_COST_CENTER='Main',
            LEDGERMIND_POC_EXCHANGE_RATE='130', **dict.fromkeys(dashboard.WRITE_FLAGS,'0'))))
        self.api = Mock(base='http://localhost:8080')
        self.api.has_active_source_po.return_value = False
        self.api.invoices_for_po.return_value = []
        self.api.supplier_id.return_value = 'SUP-1'
        self.api.request.side_effect = self.request
        self.erp = self.enterContext(patch.object(dashboard, 'ERPNext', return_value=self.api))
        self.rows = [candidate('CF25/PO1','40.10'), candidate('CF25/PO2','20.00')]
        self.ranked = self.enterContext(patch.object(batches, 'get_overbilling_cases')).invoke
        self.ranked.return_value = self.rows
        self.fresh = self.enterContext(patch.object(poc, 'get_overbilling_cases')).invoke
        self.fresh.side_effect = lambda args: [dict(row) for row in self.rows if row['po_number']==args['po_number']]
        self.plans=batches.BatchPlans(self.root/'ledgermind-batches.sqlite3')
        # Existing CLI-compatible immutable plan. Do not initialize operations or runs.
        self.plan=batches.plan_batch(self.api, dashboard._ReviewOperations(self.root), self.plans,
                                     limit=2, max_total_jod='100', scan_limit=5)
        self.batch_id=self.plan['batch_id']
        self.url='/api/ledgermind/batches/'+self.batch_id
        self.client=app.test_client()
        self.client.get('/ledgermind').close()
        self.api.reset_mock()
        self.fresh.reset_mock()

    def request(self, kind, **kwargs):
        self.assertNotIn('json',kwargs)
        if '/' not in kind:
            return []
        doctype,name=kind.split('/',1)
        name=unquote(name)
        masters={
            'Company':dict(default_currency='INR'),
            'Account':(dict(company=poc.COMPANY,account_currency='JOD',account_type='Payable',is_group=0,disabled=0)
                       if name==poc.PAYABLE else dict(company=poc.COMPANY,account_currency='INR',
                           account_type='Stock Received But Not Billed',root_type='Liability',is_group=0,disabled=0)),
            'Cost Center':dict(company=poc.COMPANY,is_group=0,disabled=0),
            'Item':dict(disabled=0,is_purchase_item=1,stock_uom='Nos')}
        return dict(masters[doctype],name=name)

    def detail(self):
        return self.client.get(self.url,headers=self.headers)

    def verify(self):
        return self.client.post(self.url+'/review',headers=self.headers,json={'batch_id':self.batch_id})

    def preview(self):
        r=self.verify()
        self.assertEqual(r.status_code,200,r.get_json())
        return r.get_json()

    def approve(self, preview, **extra):
        payload=dict(review_id=preview['review_id'],confirm=self.batch_id,**extra)
        return self.client.post(self.url+'/approve',headers=self.headers,json=payload)

    def get_run(self):
        return dashboard._ReviewRuns(self.root).get(self.batch_id)

    def no_side_effects(self):
        self.api.create_supplier.assert_not_called()
        self.api.submit_purchase_return.assert_not_called()
        self.assertTrue(all('json' not in call.kwargs for call in self.api.request.call_args_list))
        self.assertFalse((self.root/'ledgermind-email.sqlite3').exists())

    def test_detail_is_offline_and_preview_preserves_database_bytes(self):
        before=self.plans.path.read_bytes()
        detail=self.detail().get_json()
        self.assertEqual(detail['status'],'Planned')
        self.assertEqual(detail['planned_count'],2)
        self.assertTrue(detail['review_allowed'])
        self.assertEqual(detail['candidates'][0]['supplier_id'],'SUP-1')
        self.assertNotIn('evidence',detail['candidates'][0])
        self.erp.assert_not_called()
        self.fresh.assert_not_called()
        v=self.preview()
        self.assertEqual(v['status'],'Verified')
        self.assertEqual(v['accounting_configuration']['rate'],'130')
        self.assertEqual(v['total_company_currency_inr'],'7813.00')
        self.assertFalse(v['execution_authorized'])
        self.assertEqual(self.plans.path.read_bytes(),before)
        self.assertIsNone(self.get_run())
        self.assertFalse((self.root/'ledgermind.sqlite3').exists())
        self.assertEqual(self.fresh.call_count,2)
        self.no_side_effects()

    def test_explicit_approval_ready_compatible_and_secret_not_returned(self):
        preview=self.preview()
        r=self.approve(preview)
        self.assertEqual(r.status_code,201,r.get_json())
        output=r.get_json()
        self.assertEqual(output['status'],'Ready')
        self.assertFalse(output['execution_authorized'])
        self.assertEqual(output['expires_in_seconds'],900)
        run=execution.BatchRuns(self.plans.path).get(self.batch_id)
        self.assertEqual(run['status'],'Ready')
        self.assertTrue(all(i['status']=='Pending' for i in run['items']))
        self.assertEqual(json.loads(run['review'])['plan_sha256'],self.plan['plan_sha256'])
        self.assertEqual(self.fresh.call_count,4)
        self.assertNotIn(run['token'],r.get_data(as_text=True))
        self.assertNotIn(run['token'],self.detail().get_data(as_text=True))
        self.assertNotIn(run['token'],self.client.get('/api/ledgermind/overview',headers=self.headers).get_data(as_text=True))
        self.assertEqual(self.detail().get_json()['status'],'Ready')
        self.assertEqual(self.approve(preview).status_code,409)
        self.assertEqual(self.get_run()['token'],run['token'])
        self.assertFalse((self.root/'ledgermind.sqlite3').exists())
        self.no_side_effects()

    def test_missing_supplier_marked_and_blocks_before_live_queries(self):
        with closing(sqlite3.connect(self.plans.path)) as db, db:
            plan=self.plans.get(self.batch_id)
            plan.pop('plan_sha256')
            plan['candidates'][0].update(supplier_id=None,supplier_action='creation_required')
            payload=batches._json(plan)
            db.execute('UPDATE batch_plans SET payload=?,payload_sha256=? WHERE batch_id=?',
                       (payload,batches._digest(payload),self.batch_id))
        detail=self.detail().get_json()
        self.assertEqual(detail['missing_supplier_count'],1)
        self.assertFalse(detail['review_allowed'])
        self.assertEqual(self.verify().status_code,409)
        self.erp.assert_not_called()
        self.assertIsNone(self.get_run())
        self.no_side_effects()

    def test_session_header_wrong_confirmation_and_untrusted_payload(self):
        preview=self.preview()
        other=app.test_client()
        other.get('/ledgermind').close()
        payload={'review_id':preview['review_id'],'confirm':self.batch_id}
        for target,body,headers in ((other,payload,self.headers),
            (self.client,payload,{}),(self.client,dict(payload,confirm='f'*32),self.headers),
            (self.client,dict(payload,approval='a'*64),self.headers)):
            self.assertIn(target.post(self.url+'/approve',json=body,headers=headers).status_code,(400,403,409))
        self.assertEqual(other.get(self.url).status_code,403)
        self.assertIsNone(self.get_run())
        self.no_side_effects()

    def test_all_flags_block_preview_and_approval(self):
        preview=self.preview()
        for flag in dashboard.WRITE_FLAGS:
            with patch.dict('os.environ',{flag:'1'}):
                self.assertEqual(self.approve(preview).status_code,409)
                self.assertEqual(self.verify().status_code,409)
        self.assertIsNone(self.get_run())
        self.no_side_effects()

    def test_expired_and_replaced_preview_cannot_approve(self):
        old=self.preview()
        new=self.preview()
        self.assertEqual(self.approve(old).status_code,409)
        for value in dashboard._review_previews.values():
            value['expires']=0
        self.assertEqual(self.approve(new).status_code,409)
        self.assertIsNone(self.get_run())

    def test_verification_expires_during_revalidation_before_save(self):
        preview=self.preview()
        for saved in dashboard._review_previews.values():
            saved['expires']=10
        with patch.object(dashboard,'monotonic',side_effect=[9,11]):
            self.assertEqual(self.approve(preview).status_code,409)
        self.assertIsNone(self.get_run())
        self.no_side_effects()

    def test_changed_evidence_and_supplier_fail_whole_approval(self):
        preview=self.preview()
        self.rows[1]['invoice_value']='999.00'
        self.assertEqual(self.approve(preview).status_code,409)
        self.assertEqual(self.approve(preview).status_code,409)
        self.assertIsNone(self.get_run())
        self.no_side_effects()

    def test_changed_config_after_preview_blocked(self):
        preview=self.preview()
        with patch.dict('os.environ',LEDGERMIND_POC_EXCHANGE_RATE='131'):
            self.assertEqual(self.approve(preview).status_code,409)
        self.assertIsNone(self.get_run())
        self.no_side_effects()

    def test_invalid_accounting_master_blocks_verification(self):
        self.api.request.side_effect=lambda *a,**k:{'name':'wrong'} if '/' in a[0] else []
        r=self.verify()
        self.assertEqual(r.status_code,409)
        self.assertIn('Accounting configuration',r.get_json()['error'])
        self.assertIsNone(self.get_run())

    def test_existing_operation_after_preview_blocks(self):
        preview=self.preview()
        operations=workflow.Operations(self.root/'ledgermind.sqlite3')
        operations.claim('CF25/PO2')
        self.assertEqual(self.approve(preview).status_code,409)
        self.assertIsNone(self.get_run())
        self.no_side_effects()

    def test_supplier_or_erp_reference_changed(self):
        preview=self.preview()
        self.api.supplier_id.return_value=None
        self.assertEqual(self.approve(preview).status_code,409)
        self.api.supplier_id.return_value='SUP-1'
        preview=self.preview()
        self.api.request.side_effect=lambda *a,**k: self.request(*a,**k) if '/' in a[0] else [{'name':'existing'}]
        self.assertEqual(self.approve(preview).status_code,409)
        self.assertIsNone(self.get_run())

    def test_ready_can_be_explicitly_reverified_but_competing_cli_token_blocks(self):
        old=self.preview()
        runs=execution.BatchRuns(self.plans.path)
        cli=execution.review_batch(self.api,dashboard._ReviewOperations(self.root),self.plans,runs,self.batch_id)
        self.assertEqual(self.approve(old).status_code,409)
        self.assertEqual(self.get_run()['token'],cli['approval'])
        new=self.preview()
        self.assertEqual(self.approve(new).status_code,201)
        self.assertNotEqual(self.get_run()['token'],cli['approval'])

    def test_atomic_compare_prepare_blocks_replacement_at_commit(self):
        preview=self.preview()
        runs=execution.BatchRuns(self.plans.path)
        original=execution.BatchRuns.prepare
        def concurrent(store,plan,token,expires,review,**kw):
            original(store,plan,'c'*64,expires,review)
            return original(store,plan,token,expires,review,**kw)
        with patch.object(execution.BatchRuns,'prepare',concurrent):
            self.assertEqual(self.approve(preview).status_code,409)
        self.assertEqual(runs.get(self.batch_id)['token'],'c'*64)

    def test_attempted_state_detail_and_review_block(self):
        preview=self.preview()
        self.assertEqual(self.approve(preview).status_code,201)
        runs=execution.BatchRuns(self.plans.path)
        self.assertTrue(runs.claim(self.batch_id,self.get_run()['token']))
        self.assertFalse(self.detail().get_json()['review_allowed'])
        self.assertEqual(self.verify().status_code,409)
        self.no_side_effects()

    def test_remote_or_transport_failure_sanitized(self):
        self.api.base='https://remote.invalid'
        self.assertNotEqual(self.verify().status_code,200)
        self.api.base='http://localhost:8080'
        self.api.request.side_effect=RuntimeError('SECRET')
        r=self.verify()
        self.assertEqual(r.status_code,503)
        self.assertNotIn('SECRET',r.get_data(as_text=True))
        self.assertIsNone(self.get_run())

    def test_approval_uncertain_response_no_replay(self):
        preview=self.preview()
        original=execution.BatchRuns.prepare
        def save_then_error(store,*a,**kw):
            original(store,*a,**kw)
            raise RuntimeError('lost response')
        with patch.object(execution.BatchRuns,'prepare',save_then_error):
            self.assertEqual(self.approve(preview).status_code,503)
        self.assertEqual(self.get_run()['status'],'Ready')
        token=self.get_run()['token']
        self.assertEqual(self.approve(preview).status_code,409)
        self.assertEqual(self.get_run()['token'],token)
        self.no_side_effects()

    def test_missing_or_tampered_plan_and_lock(self):
        self.assertEqual(self.client.get('/api/ledgermind/batches/'+'0'*32,headers=self.headers).status_code,404)
        with dashboard._scan_lock:
            self.assertEqual(self.verify().status_code,429)
        with closing(sqlite3.connect(self.plans.path)) as db, db:
            db.execute('UPDATE batch_plans SET payload=? WHERE batch_id=?',('{}',self.batch_id))
        self.assertEqual(self.detail().status_code,503)
        self.assertEqual(self.verify().status_code,503)
        self.assertIsNone(self.get_run())

if __name__=='__main__':
    unittest.main()
