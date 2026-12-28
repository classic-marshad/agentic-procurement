import base64
import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from app.ledgermind import batch_notifications as bn, batches, cli, notifications as n
from tests import test_ledger_execution


class BatchNotificationTests(unittest.TestCase):
    def setUp(self):
        fixture = test_ledger_execution.BatchExecutionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx = fixture
        self.api, self.operations, self.plans, self.runs = (
            fixture.api, fixture.operations, fixture.plans, fixture.runs)
        self.batch_id = fixture.batch_id
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.mail = bn.BatchEmails(Path(tmp.name) / 'email.sqlite3')
        self.directory = Path(tmp.name) / 'previews'
        self.enterContext(patch.dict('os.environ', INTERNAL_TEST_DOMAIN='example.test',
                          SUPPLIER_TEST_EMAIL='review@example.test', SUPPLIER_MAIL_PROVIDER='outlook',
                          LEDGERMIND_EMAIL_SEND='0', LEDGERMIND_BATCH_EMAIL_SEND='0'))
        self.transport = self.enterContext(patch.object(n.email, 'send', return_value='Microsoft Graph'))
        self.supplier_id = 'SUP-1'
        self.po = 'CF25/PO1'

    def complete(self):
        review = self.fx.review()
        with self.fx.enabled():
            result = self.fx.execute(review)
        self.assertEqual(result['status'], 'Completed')
        self.api.request.reset_mock()
        self.api.submit_purchase_return.reset_mock()

    def report(self):
        return bn.report(self.operations, self.plans, self.runs, self.batch_id)

    def preview(self, supplier_id=None):
        return bn.prepare_email(self.api, self.operations, self.plans, self.runs, self.mail,
                                self.batch_id, supplier_id or self.supplier_id, directory=self.directory)

    def send(self, preview, authorized=True, supplier_id=None):
        return bn.send_email(self.api, self.operations, self.plans, self.runs, self.mail,
                             self.batch_id, supplier_id or self.supplier_id, approval=preview['approval'],
                             authorized=authorized, directory=self.directory)

    def enabled(self):
        return patch.dict('os.environ', LEDGERMIND_EMAIL_SEND='1', LEDGERMIND_BATCH_EMAIL_SEND='1')

    def no_writes(self):
        self.api.submit_purchase_return.assert_not_called()
        self.api.create_supplier.assert_not_called()
        self.assertFalse(any('json' in call.kwargs for call in self.api.request.call_args_list))

    def test_report_offline_totals_and_group(self):
        self.complete()
        value = self.report()
        self.assertEqual(value['status'], 'Completed')
        self.assertEqual(value['planned_count'], 2)
        self.assertEqual(value['verified_submitted_total_jod'], '2970.22')
        self.assertEqual(value['counts']['Submitted'], 2)
        self.assertEqual(value['not_verified_submitted_count'], 0)
        self.assertEqual(len(value['supplier_groups']), 1)
        self.assertEqual(value['supplier_groups'][0]['supplier_id'], 'SUP-1')
        self.assertEqual(value['supplier_groups'][0]['amount_jod'], '2970.22')
        self.assertEqual(len(value['supplier_groups'][0]['items']), 2)
        self.api.request.assert_not_called()
        self.transport.assert_not_called()

    def test_preview_two_verified_pdfs_and_no_send(self):
        self.complete()
        result = self.preview()
        self.assertEqual(result['status'], 'Preview')
        self.assertEqual(result['address'], 'review@example.test')
        self.assertEqual(result['amount_jod'], '2970.22')
        self.assertIn('JOD 2,970.22', result['body'])
        self.assertIn('Internal test only', result['body'])
        self.assertIn('not supplier agreement', result['body'])
        self.assertEqual(len(result['attachments']), 2)
        for item in result['attachments']:
            data = Path(item['pdf']).read_bytes()
            self.assertTrue(data.startswith(b'%PDF-'))
            self.assertEqual(n._digest(data), item['attachment_sha256'])
            self.assertIn(item['reference'], result['body'])
            self.assertIsNone(self.mail.get(item['po']))
        self.no_writes()
        self.transport.assert_not_called()

    def test_approved_send_group_and_individual_replay_blocked(self):
        self.complete()
        # An unused individual preview is superseded by the atomic group claim.
        single = n.prepare_email(self.api, self.operations, self.mail, self.po,
                                 directory=self.directory)
        result = self.preview()
        with self.enabled():
            status = self.send(result)
            self.assertEqual(status['status'], 'Accepted')
            with self.assertRaises(ValueError):
                self.send(result)
            with self.assertRaises(ValueError):
                n.send_email(self.api, self.operations, self.mail, self.po,
                             approval=single['approval'], authorized=True, directory=self.directory)
            with self.assertRaises(ValueError):
                n.prepare_email(self.api, self.operations, self.mail, self.po, directory=self.directory)
        with self.assertRaises(ValueError):
            self.preview()
        self.transport.assert_called_once_with('SUPPLIER', result['address'], result['subject'], result['body'],
            files=[(item['attachment'], Path(item['pdf']).read_bytes()) for item in result['attachments']])
        for item in result['attachments']:
            saved = n.status(self.mail, item['po'])
            self.assertEqual(saved['status'], 'Accepted')
            self.assertEqual(saved['batch_id'], self.batch_id)
        self.assertEqual(bn.status(bn.BatchEmails(self.mail.path), self.batch_id, self.supplier_id)['status'], 'Accepted')
        self.no_writes()

    def test_existing_individual_attempt_blocks_group_before_preview(self):
        self.complete()
        single = n.prepare_email(self.api, self.operations, self.mail, self.po, directory=self.directory)
        with self.enabled():
            n.send_email(self.api, self.operations, self.mail, self.po, approval=single['approval'],
                         authorized=True, directory=self.directory)
        with self.assertRaises(ValueError):
            self.preview()
        self.assertIsNone(self.mail.get_group(self.batch_id, self.supplier_id))
        self.assertIsNone(self.mail.get('CF25/PO2'))
        self.transport.assert_called_once()

    def test_individual_claim_after_group_preview_blocks_atomic_group(self):
        self.complete()
        result = self.preview()
        single = n.prepare_email(self.api, self.operations, self.mail, 'CF25/PO2', directory=self.directory)
        self.assertTrue(self.mail.claim('CF25/PO2', single['approval']))
        with self.enabled(), self.assertRaises(ValueError):
            self.send(result)
        self.assertEqual(self.mail.get_group(self.batch_id, self.supplier_id)['status'], 'Preview')
        self.assertIsNone(self.mail.get(self.po))
        self.transport.assert_not_called()

    def test_concurrent_single_group_claim_one_winner(self):
        self.complete()
        result = self.preview()
        individual = n.prepare_email(self.api, self.operations, self.mail, self.po, directory=self.directory)
        preview = json.loads(self.mail.get_group(self.batch_id, self.supplier_id)['preview'])
        def group_claim():
            try:
                return self.mail.claim_group(self.batch_id, self.supplier_id, result['approval'], preview)
            except ValueError:
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(group_claim)
            b = pool.submit(self.mail.claim, self.po, individual['approval'])
            self.assertEqual(sorted([a.result(), b.result()]), [False, True])
        self.transport.assert_not_called()

    def test_concurrent_group_claim_one_winner(self):
        self.complete()
        result = self.preview()
        saved = json.loads(self.mail.get_group(self.batch_id, self.supplier_id)['preview'])
        with ThreadPoolExecutor(max_workers=2) as pool:
            values = list(pool.map(lambda _: self.mail.claim_group(
                self.batch_id, self.supplier_id, result['approval'], saved), range(2)))
        self.assertEqual(sorted(values), [False, True])
        self.transport.assert_not_called()

    def test_policy_flags_and_explicit_authorization(self):
        self.complete()
        with patch.dict('os.environ', LEDGERMIND_POSTING_DRAFTS='1'), self.assertRaises(ValueError):
            self.preview()
        with patch.dict('os.environ', LEDGERMIND_BATCH_EMAIL_SEND='1'), self.assertRaises(ValueError):
            self.preview()
        result = self.preview()
        with self.assertRaises(ValueError):
            self.send(result)
        with self.enabled():
            with self.assertRaises(ValueError):
                self.send(result, authorized=False)
            for flag in ('LEDGERMIND_EMAIL_SEND', 'LEDGERMIND_BATCH_EMAIL_SEND'):
                with patch.dict('os.environ', {flag:'0'}), self.assertRaises(ValueError):
                    self.send(result)
            for flag in bn.POSTING_FLAGS:
                with patch.dict('os.environ', {flag:'1'}), self.assertRaises(ValueError):
                    self.send(result)
        self.transport.assert_not_called()

    def test_expired_replaced_wrong_and_supplier_mismatch(self):
        self.complete()
        result = self.preview()
        with self.enabled():
            with self.assertRaises(ValueError):
                self.send(dict(result, approval='a'*64))
            with self.assertRaises(ValueError):
                self.send(result, supplier_id='SUP-OTHER')
            with patch.object(bn, 'time', return_value=self.mail.get_group(self.batch_id, self.supplier_id)['expires']+1):
                with self.assertRaises(ValueError):
                    self.send(result)
        new = self.preview()
        self.assertNotEqual(result['approval'], new['approval'])
        with self.enabled(), self.assertRaises(ValueError):
            self.send(result)
        self.transport.assert_not_called()

    def test_changed_recipient_or_provider(self):
        self.complete()
        result = self.preview()
        with self.enabled():
            with patch.dict('os.environ', SUPPLIER_TEST_EMAIL='other@example.test'), self.assertRaises(ValueError):
                self.send(result)
            with patch.dict('os.environ', SUPPLIER_MAIL_PROVIDER='smtp', SMTP_HOST='smtp.example.test',
                            SMTP_FROM='sender@example.test'), self.assertRaises(ValueError):
                self.send(result)
        self.transport.assert_not_called()

    def test_disallowed_recipient_and_wrong_instance(self):
        self.complete()
        with patch.dict('os.environ', SUPPLIER_TEST_EMAIL='test@external.test'), self.assertRaises(ValueError):
            self.preview()
        for base in ('https://remote.example.test', 'http://localhost:9999'):
            with patch.object(self.api, 'base', base), self.assertRaises(ValueError):
                self.preview()
        self.transport.assert_not_called()

    def test_changed_document_or_evidence_blocks_send(self):
        self.complete()
        result = self.preview()
        reference = result['attachments'][1]['reference']
        doc = self.fx.docs[reference]
        for change in ({'docstatus': 2}, {'outstanding_amount': '0'}, {'modified': 'later'},
                       {'custom_dbx_buyer_name': 'Changed'}):
            with self.subTest(change=change), patch.dict(doc, change), self.enabled(), self.assertRaises(ValueError):
                self.send(result)
        self.assertEqual(self.mail.get_group(self.batch_id, self.supplier_id)['status'], 'Preview')
        self.transport.assert_not_called()

    def test_changed_or_missing_pdf_blocks_group(self):
        self.complete()
        result = self.preview()
        path = Path(result['attachments'][1]['pdf'])
        path.write_bytes(b'%PDF-not-same')
        with self.enabled(), self.assertRaises(ValueError):
            self.send(result)
        path.unlink()
        with self.enabled(), self.assertRaises(OSError):
            self.send(result)
        self.assertIsNone(self.mail.get(self.po))
        self.transport.assert_not_called()

    def test_combined_attachment_limit(self):
        self.complete()
        with patch.object(bn, 'MAX_TOTAL_BYTES', 1), self.assertRaises(ValueError):
            self.preview()
        self.assertIsNone(self.mail.get_group(self.batch_id, self.supplier_id))
        self.transport.assert_not_called()

    def test_unconfirmed_provider_and_replay_block(self):
        self.complete()
        result = self.preview()
        self.transport.side_effect = TimeoutError('sensitive internal exception')
        with self.enabled():
            status = self.send(result)
            self.assertEqual(status['status'], 'Unconfirmed')
            self.assertNotIn('sensitive', status['error'])
            with self.assertRaises(ValueError):
                self.send(result)
        self.assertEqual(n.status(self.mail, self.po)['status'], 'Unconfirmed')
        self.transport.assert_called_once()

    def test_unexpected_provider_is_unconfirmed(self):
        self.complete()
        result = self.preview()
        self.transport.return_value = 'SMTP'
        with self.enabled():
            self.assertEqual(self.send(result)['status'], 'Unconfirmed')
        self.assertEqual(n.status(self.mail, self.po)['status'], 'Unconfirmed')

    def test_interrupted_claim_and_persist_failure_block_replay(self):
        self.complete()
        result = self.preview()
        with self.enabled():
            with patch.object(self.mail, 'finish_group', side_effect=sqlite3.OperationalError('write failed')):
                with self.assertRaises(sqlite3.OperationalError):
                    self.send(result)
            with self.assertRaises(ValueError):
                self.send(result)
        self.assertEqual(bn.status(self.mail, self.batch_id, self.supplier_id)['status'], 'Sending')
        self.assertEqual(n.status(self.mail, self.po)['status'], 'Sending')
        self.transport.assert_called_once()

    def test_partial_batch_only_submitted_member_included(self):
        review = self.fx.review()
        def submit(doc, *, authorized=False):
            if doc['bill_no'] == 'POC-CF25/PO2':
                raise TimeoutError('unknown')
            return self.fx.submit(doc, authorized=authorized)
        self.api.submit_purchase_return.side_effect = submit
        with self.fx.enabled():
            result = self.fx.execute(review)
        self.assertEqual(result['status'], 'Stopped')
        report = self.report()
        self.assertEqual(report['counts']['Unconfirmed'], 1)
        self.assertEqual(report['verified_submitted_total_jod'], '1857.00')
        preview = self.preview()
        self.assertEqual(preview['amount_jod'], '1857.00')
        self.assertIn('1 of 2 POs', preview['body'])
        self.assertIn('1 not verified as submitted', preview['body'])
        self.assertNotIn('CF25/PO2', preview['body'])
        self.assertEqual([i['po'] for i in preview['attachments']], [self.po])
        with self.enabled():
            self.assertEqual(self.send(preview)['status'], 'Accepted')
        self.assertIsNone(self.mail.get('CF25/PO2'))

    def test_ready_batch_cannot_notify(self):
        self.fx.review()
        self.assertEqual(self.report()['counts']['Pending'], 2)
        with self.assertRaises(ValueError):
            self.preview()
        self.transport.assert_not_called()

    def test_operation_or_plan_binding_mismatch(self):
        self.complete()
        row = self.operations.get(self.po)
        value = json.loads(row['evidence'])
        value['batch_id'] = 'a'*32
        self.operations.advance(self.po, 'Submitted', 'Submitted', evidence=json.dumps(value))
        with self.assertRaises(ValueError):
            self.report()
        with self.assertRaises(ValueError):
            self.preview()
        self.transport.assert_not_called()

    def test_supplier_groups_independent_approval(self):
        # Plan freshly with two distinct supplier IDs and names.
        self.fx.rows[1]['supplier_name'] = 'Second Supplier'
        self.api.supplier_id.side_effect = lambda name: 'SUP-2' if name == 'Second Supplier' else 'SUP-1'
        original = self.fx.request
        def request(kind, **kwargs):
            value = original(kind, **kwargs)
            if 'json' in kwargs:
                self.fx.docs[value['name']]['supplier_name'] = kwargs['json']['custom_dbx_supplier_name']
            return value
        self.api.request.side_effect = request
        self.fx.plan = batches.plan_batch(self.api, self.operations, self.plans, limit=2,
                                           max_total_jod='3000', scan_limit=5)
        self.batch_id = self.fx.batch_id = self.fx.plan['batch_id']
        self.complete()
        report = self.report()
        self.assertEqual([g['supplier_id'] for g in report['supplier_groups']], ['SUP-1', 'SUP-2'])
        first, second = self.preview(), self.preview('SUP-2')
        self.assertEqual(len(first['attachments']), 1)
        self.assertEqual(len(second['attachments']), 1)
        self.assertNotIn('CF25/PO2', first['body'])
        with self.enabled():
            with self.assertRaises(ValueError):
                self.send(first, supplier_id='SUP-2')
            self.assertEqual(self.send(first)['status'], 'Accepted')
            self.assertEqual(self.send(second, supplier_id='SUP-2')['status'], 'Accepted')
        self.assertEqual(self.transport.call_count, 2)

    def test_cli_report_and_status_offline_no_tokens(self):
        self.complete()
        result = self.preview()
        with patch.object(cli, 'Operations', return_value=self.operations), \
             patch.object(batches, 'BatchPlans', return_value=self.plans), \
             patch.object(bn.execution, 'BatchRuns', return_value=self.runs), \
             patch.object(bn, 'BatchEmails', return_value=self.mail), \
             patch.object(cli, 'ERPNext') as erp, patch('builtins.print') as display:
            for action in ('batch-report', 'batch-email-status'):
                with patch('sys.argv', ['cli', action, self.batch_id]):
                    cli.main()
                value = display.call_args.args[0]
                self.assertNotIn(result['approval'], value)
            erp.assert_not_called()

    def test_cli_preview_and_send_dispatch(self):
        self.complete()
        token = 'a'*64
        with patch.object(cli, 'Operations', return_value=self.operations), \
             patch.object(batches, 'BatchPlans', return_value=self.plans), \
             patch.object(bn.execution, 'BatchRuns', return_value=self.runs), \
             patch.object(bn, 'BatchEmails', return_value=self.mail), \
             patch.object(cli, 'ERPNext', return_value=self.api), \
             patch.object(bn, 'prepare_email', return_value={'status': 'Preview'}) as prepare, \
             patch.object(bn, 'send_email', return_value={'status': 'Unconfirmed'}) as send, \
             patch('builtins.print'):
            args = [self.batch_id, '--supplier-id', self.supplier_id]
            with patch('sys.argv', ['cli', 'batch-email-preview', *args]):
                cli.main()
            prepare.assert_called_once_with(self.api, self.operations, self.plans, self.runs,
                                            self.mail, self.batch_id, self.supplier_id)
            with patch('sys.argv', ['cli', 'batch-email-send', *args, '--confirm', self.batch_id, '--approval', token]):
                with self.assertRaises(SystemExit) as error:
                    cli.main()
            self.assertEqual(error.exception.code, 1)
            send.assert_called_once_with(self.api, self.operations, self.plans, self.runs, self.mail,
                                         self.batch_id, self.supplier_id, approval=token, authorized=True)

    def test_cli_requires_supplier_and_confirmation(self):
        for args in (['batch-email-preview', self.batch_id],
                     ['batch-email-send', self.batch_id, '--supplier-id', self.supplier_id]):
            with patch('sys.argv', ['cli', *args]), patch.object(cli, 'ERPNext') as erp:
                with self.assertRaises(SystemExit):
                    cli.main()
                erp.assert_not_called()


class MultipleAttachmentTransportTests(unittest.TestCase):
    def setUp(self):
        self.files = [('one.pdf', b'%PDF-first'), ('two.pdf', b'%PDF-second')]
        self.enterContext(patch.dict('os.environ', INTERNAL_TEST_DOMAIN='example.test',
                          SUPPLIER_TEST_EMAIL='review@example.test', SUPPLIER_MAIL_PROVIDER='outlook'))

    def test_outlook_array_preserves_exact_pdfs_and_recipient(self):
        with patch.object(n.email.subprocess, 'run', return_value=Mock(returncode=0)) as run:
            result = n.email.send('SUPPLIER', 'review@example.test', 'subject', 'body', files=self.files)
        self.assertEqual(result, 'Microsoft Graph')
        payload = json.loads(run.call_args.kwargs['input'])
        self.assertIsNone(payload['attachment'])
        self.assertEqual([(i['name'], base64.b64decode(i['content'])) for i in payload['attachments']], self.files)
        self.assertEqual(payload['address'], 'review@example.test')
        run.assert_called_once()

    def test_smtp_multi_attachment_mime(self):
        with patch.dict('os.environ', SUPPLIER_MAIL_PROVIDER='smtp', SMTP_HOST='smtp.example.test',
                        SMTP_FROM='sender@example.test', SMTP_USER=''), patch.object(n.email.smtplib, 'SMTP') as smtp:
            self.assertEqual(n.email.send('SUPPLIER', 'review@example.test', 'subject', 'body', files=self.files), 'SMTP')
            message = smtp.return_value.__enter__.return_value.send_message.call_args.args[0]
        self.assertEqual([(i.get_filename(), i.get_payload(decode=True)) for i in message.iter_attachments()], self.files)

    def test_invalid_files_or_recipient_never_contact_transport(self):
        with patch.object(n.email.subprocess, 'run') as run:
            for files in ([], [self.files[0], self.files[0]], [('x.pdf', b'bad')],
                          [('../x.pdf', b'%PDF-a')], [('x.pdf', b'%PDF-' + b'a' * (2*1024*1024))]):
                with self.subTest(files=len(files)), self.assertRaises(ValueError):
                    n.email.send('SUPPLIER', 'review@example.test', 'subject', 'body', files=files)
            with self.assertRaises(ValueError):
                n.email.send('SUPPLIER', 'supplier@external.test', 'subject', 'body', files=self.files)
            with self.assertRaises(ValueError):
                n.email.send('SUPPLIER', 'review@example.test', 'subject', 'body', file=self.files[0], files=self.files)
            run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
