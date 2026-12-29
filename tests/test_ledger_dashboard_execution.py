"""Dedicated dashboard execution exercises the real engine against isolated fake ERP."""
import json
import os
import unittest
from unittest.mock import patch

from chat import app
from app.ledgermind import dashboard as d, execution as e, workflow
from tests import test_ledger_execution as fixture


class DashboardExecutionTests(unittest.TestCase):
    headers = {'X-Local-Chat': '1'}

    def setUp(self):
        self.f = fixture.BatchExecutionTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.root = self.f.plans.path.parent
        self.f.plans.path.rename(self.root / 'ledgermind-batches.sqlite3')
        self.f.operations.path.rename(self.root / 'ledgermind.sqlite3')
        self.f.plans.path = self.f.runs.path = self.root / 'ledgermind-batches.sqlite3'
        self.f.operations.path = self.root / 'ledgermind.sqlite3'
        self.enterContext(patch.object(d, 'INSTANCE_DIRECTORY', self.root))
        self.enterContext(patch.object(d, '_review_previews', {}))
        self.enterContext(patch.object(d, '_execution_approvals', {}))
        self.enterContext(patch.object(d, 'ERPNext', return_value=self.f.api))
        self.enterContext(patch.dict(os.environ, {**dict.fromkeys(d.WRITE_FLAGS[:3], '1'),
            **dict.fromkeys(d.WRITE_FLAGS[3:], '0'), 'LEDGERMIND_UI_EXECUTE': '1'}))
        self.client = app.test_client()
        self.client.get('/ledgermind').close()
        self.id = self.f.batch_id
        self.url = '/api/ledgermind/batches/' + self.id

    def call(self, action, data, client=None):
        return (client or self.client).post(self.url + '/' + action, headers=self.headers, json=data)

    def detail(self, client=None):
        return (client or self.client).get(self.url, headers=self.headers).get_json()

    def prepare(self):
        v = self.call('review', {'batch_id': self.id})
        self.assertEqual(v.status_code, 200, v.get_json())
        r = self.call('approve', {'confirm': self.id, 'review_id': v.get_json()['review_id']})
        self.assertEqual(r.status_code, 201, r.get_json())
        self.f.no_writes()
        return r.get_json()

    def payload(self, grant):
        return dict(confirm=self.id, execution_id=grant['execution_id'],
                    workers_stopped=True, authorize_submission=True)

    def execute(self, grant, **overrides):
        return self.call('execute', {**self.payload(grant), **overrides})

    def test_success_real_engine_no_replay_or_email(self):
        grant = self.prepare()
        self.assertTrue(grant['execution_available'])
        detail = self.detail()
        self.assertTrue(detail['execution_available'])
        self.assertEqual(detail['execution_id'], grant['execution_id'])
        self.assertEqual(detail['execution_review']['total_jod'], '2970.22')
        token = self.f.runs.get(self.id)['token']
        self.assertNotIn(token, json.dumps([grant, detail]))
        response = self.execute(grant)
        self.assertEqual(response.status_code, 200, response.get_json())
        result = response.get_json()
        self.assertEqual(result['status'], 'Completed')
        self.assertEqual(result['recorded_submitted_total_jod'], '2970.22')
        self.assertEqual(len(self.f.posts), 2)
        self.assertEqual(self.f.api.submit_purchase_return.call_count, 2)
        self.assertTrue(all(x['status'] == 'Submitted' and x['reference'] for x in result['candidates']))
        self.assertFalse(result['execution_available'])
        self.assertNotIn(token, response.get_data(as_text=True))
        self.assertEqual(self.execute(grant).status_code, 409)
        self.assertFalse(self.detail()['execution_available'])
        self.assertEqual(len(self.f.posts), 2)
        self.f.api.create_supplier.assert_not_called()
        self.assertFalse((self.root / 'ledgermind-email.sqlite3').exists())

    def test_normal_mode_cannot_execute_even_with_ready(self):
        with patch.dict(os.environ, {**dict.fromkeys(d.WRITE_FLAGS, '0'), 'LEDGERMIND_UI_EXECUTE': '0'}):
            grant = self.prepare()
            self.assertFalse(grant['execution_available'])
            self.assertFalse(self.detail()['execution_available'])
        self.assertEqual(self.execute({'execution_id': 'a'*32}).status_code, 409)
        self.f.no_writes()

    def test_wrong_session_and_confirmation_and_untrusted_fields(self):
        grant = self.prepare()
        other = app.test_client()
        other.get('/ledgermind').close()
        self.assertFalse(self.detail(other)['execution_available'])
        self.assertEqual(self.call('execute', self.payload(grant), other).status_code, 409)
        for extra in ({'confirm':'wrong'}, {'workers_stopped':1}, {'authorize_submission':False}, {'amount':'1'}):
            self.assertEqual(self.execute(grant, **extra).status_code, 400)
        self.assertEqual(self.client.post(self.url+'/execute', json=self.payload(grant)).status_code, 403)
        self.f.no_writes()

    def test_expired_replaced_and_restart_grants(self):
        first = self.prepare()
        second = self.prepare()
        self.assertEqual(self.execute(first).status_code, 409)
        with patch.object(d, '_execution_approvals', {}):
            self.assertFalse(self.detail()['execution_available'])
            self.assertEqual(self.execute(second).status_code, 409)
        with patch.object(d, 'monotonic', return_value=10**15):
            self.assertFalse(self.detail()['execution_available'])
            self.assertEqual(self.execute(second).status_code, 409)
        self.f.no_writes()

    def test_cli_replacement_invalidates_ui_grant(self):
        grant = self.prepare()
        self.f.review()
        self.assertFalse(self.detail()['execution_available'])
        self.assertEqual(self.execute(grant).status_code, 409)
        self.f.no_writes()

    def test_flags_and_remote_block(self):
        grant = self.prepare()
        for key in d.WRITE_FLAGS:
            with patch.dict(os.environ, {key:'0' if key in d.WRITE_FLAGS[:3] else '1'}):
                self.assertFalse(self.detail()['execution_available'])
                self.assertEqual(self.execute(grant).status_code, 409)
        with patch.object(self.f.api,'base','https://example.com'):
            result = self.execute(grant)
            self.assertEqual(result.status_code, 503)
            self.assertNotIn('example.com',result.get_data(as_text=True))
        self.assertEqual(self.execute(grant).status_code,409)
        self.f.no_writes()

    def test_changed_evidence_prevents_writes(self):
        grant = self.prepare()
        self.f.rows[0]['net_potential_recovery_JOD'] = '1.00'
        self.assertEqual(self.execute(grant).status_code,503)
        self.assertFalse(self.detail()['execution_available'])
        self.f.no_writes()

    def test_failed_submission_stops_and_preserves_journal(self):
        grant = self.prepare()
        self.f.api.submit_purchase_return.side_effect = RuntimeError('private upstream details')
        r = self.execute(grant)
        self.assertEqual(r.status_code,200,r.get_json())
        result = r.get_json()
        self.assertEqual(result['status'],'Stopped')
        self.assertEqual([i['status'] for i in result['candidates']],['Unconfirmed','Pending'])
        self.assertNotIn('private upstream',r.get_data(as_text=True))
        self.assertEqual(len(self.f.posts),1)
        self.assertEqual(self.execute(grant).status_code,409)

    def test_uncertain_response_consumes_grant(self):
        grant = self.prepare()
        real = e.execute_batch
        def lost(*args, **kwargs):
            real(*args, **kwargs)
            raise RuntimeError('response lost')
        with patch.object(e,'execute_batch',side_effect=lost):
            self.assertEqual(self.execute(grant).status_code,503)
        self.assertEqual(self.detail()['status'],'Completed')
        self.assertEqual(self.execute(grant).status_code,409)
        self.assertEqual(len(self.f.posts),2)

    def test_dedicated_mode_blocks_other_routes_and_lock(self):
        self.assertEqual(self.client.post('/chat',json={}).status_code,403)
        self.assertEqual(self.client.get('/ledgermind', environ_overrides={'REMOTE_ADDR':'192.0.2.1'}).status_code,403)
        self.assertEqual(self.client.get('/api/ledgermind/candidates',headers=self.headers).status_code,409)
        self.assertEqual(self.client.post('/api/ledgermind/plans',headers=self.headers,json={}).status_code,409)
        grant = self.prepare()
        with d._scan_lock:
            self.assertEqual(self.execute(grant).status_code,429)
        self.f.no_writes()
