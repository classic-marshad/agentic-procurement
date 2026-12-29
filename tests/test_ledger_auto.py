"""The one-click job against the real engine, with fake ERPNext, warehouse and mail."""
import copy
import json
import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from app.databricks import client as warehouse_client
from app.erpnext import poc
from app.ledgermind import auto, dashboard as d, flags, notifications as n, workflow
from chat import app
from tests import test_ledger_batches, test_ledger_execution

OFF = dict.fromkeys(auto.WRITE_FLAGS, '0')


class AutoProcessTests(unittest.TestCase):
    headers = {'X-Local-Chat': '1'}
    count = 45

    def setUp(self):
        self.fx = test_ledger_execution.BatchExecutionTests()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.api = self.fx.api
        self.suppliers = {'Example Supplier': 'SUP-1', 'Second Supplier': 'SUP-2'}
        self.fx.rows[:] = [test_ledger_batches.candidate(
            f'CF25/PO{i:03}', '100.00', 'Second Supplier' if i % 9 == 0 else 'Example Supplier')
            for i in range(1, self.count + 1)]
        self.api.supplier_id.side_effect = lambda name: self.suppliers.get(name)
        self.api.create_supplier.side_effect = self.create_supplier
        self.api.request.side_effect = self.request
        source = self.enterContext(patch.object(auto, 'get_overbilling_cases'))
        source.invoke.side_effect = lambda a: copy.deepcopy(
            self.fx.rows[a['offset_rows']:a['offset_rows'] + a['limit']])
        self.enterContext(patch.object(d, 'INSTANCE_DIRECTORY', self.root))
        self.enterContext(patch.object(d, 'ERPNext', return_value=self.api))
        self.enterContext(patch.object(auto, '_lists', {}))
        self.enterContext(patch.object(auto, '_job', None))
        self.enterContext(patch.dict(os.environ, {**OFF, 'LEDGERMIND_UI_PROCESS': '1',
            'LEDGERMIND_UI_EXECUTE': '0', 'INTERNAL_TEST_DOMAIN': 'example.test',
            'SUPPLIER_TEST_EMAIL': 'me@example.test', 'SUPPLIER_MAIL_PROVIDER': 'outlook'}))
        self.mails = []
        self.send = self.enterContext(patch.object(n.email, 'send', side_effect=self.mail))
        start = auto.start
        self.enterContext(patch.object(auto, 'start',
                          side_effect=lambda *a, **k: start(*a, **k, background=False)))
        self.client = app.test_client()
        self.client.get('/ledgermind').close()

    def mail(self, role, address, subject, body, *, files=None, **_):
        self.mails.append((address, [name for name, data in files]))
        return 'Microsoft Graph'

    def create_supplier(self, name):
        self.suppliers[name] = 'SUP-NEW'
        return 'SUP-NEW'

    def request(self, kind, **kwargs):
        if 'json' in kwargs:
            result = self.fx.request(kind, **kwargs)
            doc = self.fx.docs[result['name']]
            doc['supplier_name'] = next(k for k, v in self.suppliers.items() if v == doc['supplier'])
            return result
        if '/' in kind:
            return self.fx.request(kind, **kwargs)
        filters = json.loads(kwargs['params']['filters'])
        field, op, value = filters[0][-3:]
        if op == 'in':
            if kind == 'Supplier':
                return [dict(name=self.suppliers[x], supplier_name=x, disabled=0)
                        for x in value if x in self.suppliers]
            return [{'name': name} for name, doc in self.fx.docs.items() if doc.get(field) in value][:1]
        return self.fx.request(kind, **kwargs)

    def listing(self):
        response = self.client.get('/api/ledgermind/eligible', headers=self.headers)
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()

    def process(self, listing, pos=None, create=False):
        return self.client.post('/api/ledgermind/process', headers=self.headers, json=dict(
            scan_id=listing['scan_id'], selected_pos=pos or [r['po'] for r in listing['rows']],
            create_suppliers=create, confirm=True))

    def job(self):
        return self.client.get('/api/ledgermind/process', headers=self.headers).get_json()['job']

    def states(self):
        return {item['po']: item['status'] for item in self.job()['items']}

    def assert_idle(self):
        self.assertFalse(d._scan_lock.locked())
        self.assertEqual({k: flags.get(k) for k in auto.WRITE_FLAGS}, OFF)

    def test_lists_every_po_then_posts_and_mails_in_groups_of_twenty(self):
        listing = self.listing()
        self.assertEqual(len(listing['rows']), 45)
        self.assertEqual(listing['recipient'], 'me@example.test')
        self.assertEqual(self.fx.posts, [])
        response = self.process(listing)
        self.assertEqual(response.status_code, 202, response.get_json())
        job = self.job()
        self.assertEqual(job['state'], 'Completed', job['message'])
        self.assertEqual(len(job['batches']), 3)
        self.assertEqual(set(self.states().values()), {'Submitted'})
        self.assertEqual(len(self.fx.posts), 45)
        attached = [name for _, names in self.mails for name in names]
        self.assertEqual(len(attached), 45)
        self.assertEqual(len(set(attached)), 45)
        self.assertEqual({address for address, _ in self.mails}, {'me@example.test'})
        self.assertEqual(len(self.mails), 6)  # two suppliers in each of three groups
        self.assert_idle()
        # Nothing can be replayed: the list is spent and the POs are claimed.
        self.assertEqual(self.process(listing).status_code, 409)
        self.assertEqual(self.listing()['rows'], [])
        self.assertEqual(self.client.get('/api/ledgermind/overview', headers=self.headers).status_code, 200)
        self.assertEqual(self.client.get('/api/ledgermind/batches/' + job['batches'][0],
                                         headers=self.headers).status_code, 200)

    def test_missing_supplier_skipped_unless_ticked(self):
        del self.suppliers['Second Supplier']
        listing = self.listing()
        self.assertEqual(sum(r['supplier_action'] == 'create' for r in listing['rows']), 5)
        self.process(listing)
        self.assertEqual(list(self.states().values()).count('Skipped'), 5)
        self.assertEqual(len(self.fx.posts), 40)
        self.api.create_supplier.assert_not_called()
        self.process(self.listing(), create=True)
        self.assertEqual(set(self.states().values()), {'Submitted'})
        self.assertEqual(self.api.create_supplier.call_count, 1)
        self.assertEqual(len(self.fx.posts), 45)

    def test_changed_po_is_skipped_and_the_rest_continue(self):
        listing = self.listing()
        self.fx.rows[1] = test_ledger_batches.candidate('CF25/PO002', '90.00')
        self.process(listing)
        self.assertEqual(self.states()['CF25/PO002'], 'Skipped')
        self.assertEqual(self.job()['state'], 'Completed')
        self.assertEqual(len(self.fx.posts), 44)

    def test_block_just_before_creation_replans_the_remainder(self):
        real = workflow.process
        source = self.fx.exact_rows
        listing = self.listing()

        def process(api, store, po, **kwargs):
            if po == 'CF25/PO002':
                # Changes the source after PO002 finishes, so PO003 is blocked pre-write.
                result = real(api, store, po, **kwargs)
                self.fx.rows[2] = test_ledger_batches.candidate('CF25/PO003', '90.00')
                return result
            return real(api, store, po, **kwargs)

        self.fx.exact.invoke.side_effect = source
        with patch.object(workflow, 'process', side_effect=process):
            self.process(listing, pos=[f'CF25/PO{i:03}' for i in range(1, 6)])
        self.assertEqual(self.states(), {'CF25/PO001': 'Submitted', 'CF25/PO002': 'Submitted',
                         'CF25/PO003': 'Skipped', 'CF25/PO004': 'Submitted', 'CF25/PO005': 'Submitted'})
        self.assertEqual(self.job()['state'], 'Completed', self.job()['message'])
        self.assertEqual(sum(len(names) for _, names in self.mails), 4)
        self.assert_idle()

    def test_unconfirmed_submission_stops_and_mails_only_verified_notes(self):
        real = self.fx.submit

        def submit(doc, *, authorized=False):
            if doc['bill_no'] == 'POC-CF25/PO003':
                raise OSError('connection lost')
            return real(doc, authorized=authorized)

        self.api.submit_purchase_return.side_effect = submit
        self.process(self.listing())
        states = self.states()
        self.assertEqual(self.job()['state'], 'Stopped')
        self.assertEqual(states['CF25/PO003'], 'Unconfirmed')
        self.assertEqual(list(states.values()).count('Submitted'), 2)
        self.assertEqual(list(states.values()).count('Not attempted'), 42)
        self.assertEqual(len(self.fx.posts), 3)
        self.assertEqual(sum(len(names) for _, names in self.mails), 2)
        self.assert_idle()

    def test_unconfirmed_mail_stops_without_resend_or_more_posting(self):
        self.send.side_effect = OSError('mail down')
        self.process(self.listing())
        self.assertEqual(self.job()['state'], 'Stopped')
        self.assertEqual(self.job()['emails'][0]['status'], 'Unconfirmed')
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(len(self.fx.posts), 20)
        self.assert_idle()

    def test_disabled_or_unconfigured_creates_nothing(self):
        listing = self.listing()
        with patch.dict(os.environ, SUPPLIER_TEST_EMAIL=''):
            response = self.process(listing)
        self.assertEqual(response.status_code, 409)
        self.assertIn('Nothing was created', response.get_json()['error'])
        with patch.dict(os.environ, LEDGERMIND_UI_PROCESS='0'):
            self.assertEqual(self.process(listing).status_code, 409)
        with patch.dict(os.environ, LEDGERMIND_AUTO_SUBMIT='1'):
            self.assertEqual(self.process(listing).status_code, 409)
        self.assertEqual(self.process(listing, pos=['CF25/PO999']).status_code, 409)
        self.assertEqual(self.fx.posts, [])
        self.assertEqual(self.mails, [])
        self.assertFalse(d._scan_lock.locked())

    def test_more_than_one_hundred_and_fifty_selected_fits_the_request(self):
        self.fx.rows[:] = [test_ledger_batches.candidate(f'CF25/PO{i:05}', '1.00') for i in range(1, 451)]
        listing = self.listing()
        with patch.object(auto, '_run', side_effect=lambda *a: a[-1]()):
            self.assertEqual(self.process(listing).status_code, 202)
        self.assertEqual(len(self.job()['items']), 450)


if __name__ == '__main__':
    unittest.main()
