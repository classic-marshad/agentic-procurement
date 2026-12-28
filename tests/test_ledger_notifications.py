import hashlib
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from app.ledgermind import cli, notifications as n
from tests import test_ledger_documents


class SubmittedEmailTests(unittest.TestCase):
    def setUp(self):
        # Reuse the realistic, fully verified fake submitted invoice and store.
        fixture = test_ledger_documents.SubmittedDocumentTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.api, self.operations, self.po, self.name, self.doc = (
            fixture.api, fixture.store, fixture.po, fixture.name, fixture.doc)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.mail = n.EmailOperations(Path(temp.name) / 'email.sqlite3')
        self.directory = Path(temp.name) / 'previews'
        self.enterContext(patch.dict('os.environ', {
            'INTERNAL_TEST_DOMAIN': 'example.test', 'SUPPLIER_TEST_EMAIL': 'review@example.test',
            'SUPPLIER_MAIL_PROVIDER': 'outlook', 'LEDGERMIND_EMAIL_SEND': '0',
            'LEDGERMIND_AUTO_SUBMIT': '0', 'LEDGERMIND_POSTING_DRAFTS': '0'}))
        self.transport = self.enterContext(patch.object(n.email, 'send', return_value='Microsoft Graph'))

    def preview(self):
        return n.prepare_email(self.api, self.operations, self.mail, self.po, directory=self.directory)

    def send(self, result, authorized=True):
        return n.send_email(self.api, self.operations, self.mail, self.po,
                            approval=result['approval'], authorized=authorized, directory=self.directory)

    def enabled(self):
        return patch.dict('os.environ', LEDGERMIND_EMAIL_SEND='1')

    def test_preview_verified_internal_and_no_send(self):
        before = self.operations.get(self.po)
        result = self.preview()
        self.assertEqual(result['status'], 'Preview')
        self.assertEqual(result['address'], 'review@example.test')
        self.assertIn('[Internal test]', result['subject'])
        self.assertIn(self.name, result['body'])
        self.assertIn('JOD 1,231.92', result['body'])
        self.assertIn('submitted', result['body'])
        self.assertIn('not confirmation', result['body'])
        self.assertIn('Internal test only', result['body'])
        self.assertTrue(Path(result['pdf']).read_bytes().startswith(b'%PDF-'))
        self.assertEqual(hashlib.sha256(Path(result['pdf']).read_bytes()).hexdigest(), result['attachment_sha256'])
        self.assertEqual(self.operations.get(self.po), before)
        self.transport.assert_not_called()
        self.api.submit_purchase_return.assert_not_called()
        self.api.create_supplier.assert_not_called()

    def test_explicit_authorized_send_and_no_replay(self):
        before = self.operations.get(self.po)
        result = self.preview()
        with self.enabled():
            sent = self.send(result)
            with self.assertRaises(ValueError):
                self.send(result)
            with self.assertRaises(ValueError):
                self.preview()
        self.assertEqual(sent['status'], 'Accepted')
        self.assertIn('not confirmed', sent['note'])
        self.transport.assert_called_once_with('SUPPLIER', result['address'], result['subject'], result['body'],
                                  file=(result['attachment'], Path(result['pdf']).read_bytes()))
        self.assertEqual(n.status(n.EmailOperations(self.mail.path), self.po)['status'], 'Accepted')
        self.assertEqual(self.operations.get(self.po), before)
        self.api.submit_purchase_return.assert_not_called()

    def test_opt_in_and_authorization(self):
        result = self.preview()
        with self.assertRaises(ValueError):
            self.send(result)
        with self.enabled(), self.assertRaises(ValueError):
            self.send(result, authorized=False)
        self.transport.assert_not_called()
        self.assertEqual(self.mail.get(self.po)['status'], 'Preview')

    def test_disallowed_recipient(self):
        with patch.dict('os.environ', SUPPLIER_TEST_EMAIL='review@external.test'):
            with self.assertRaises(ValueError):
                self.preview()
        self.assertIsNone(self.mail.get(self.po))
        self.api.request.assert_not_called()
        self.transport.assert_not_called()

    def test_recipient_or_provider_change(self):
        result = self.preview()
        with self.enabled(), patch.dict('os.environ', SUPPLIER_TEST_EMAIL='different@example.test'):
            with self.assertRaises(ValueError):
                self.send(result)
        with self.enabled(), patch.dict('os.environ', SUPPLIER_MAIL_PROVIDER='smtp', SMTP_HOST='smtp.example.test',
                                         SMTP_FROM='sender@example.test'):
            with self.assertRaises(ValueError):
                self.send(result)
        self.transport.assert_not_called()

    def test_expired_or_wrong_or_replaced_approval(self):
        result = self.preview()
        with self.enabled():
            with self.assertRaises(ValueError):
                self.send(dict(result, approval='0' * 64))
            with patch.object(n, 'time', return_value=self.mail.get(self.po)['expires'] + 1):
                self.assertTrue(n.status(self.mail, self.po)['expired'])
                with self.assertRaises(ValueError):
                    self.send(result)
            newer = self.preview()
            self.assertNotEqual(result['approval'], newer['approval'])
            with self.assertRaises(ValueError):
                self.send(result)
        self.transport.assert_not_called()

    def test_changed_or_cancelled_document(self):
        result = self.preview()
        with self.enabled():
            for change in ({'docstatus': 2}, {'grand_total': '0'}, {'posting_date': '2026-12-29'},
                           {'outstanding_amount': 0}, {'custom_dbx_buyer_name': 'Other'}):
                with self.subTest(change=change):
                    self.api.invoice.return_value = dict(self.doc, **change)
                    with self.assertRaises(ValueError):
                        self.send(result)
        self.transport.assert_not_called()
        self.assertEqual(self.mail.get(self.po)['status'], 'Preview')

    def test_draft_or_unconfirmed_operation_cannot_preview(self):
        self.operations.advance(self.po, 'Submitted', 'Unconfirmed')
        with self.assertRaises(ValueError):
            self.preview()
        self.assertIsNone(self.mail.get(self.po))
        self.transport.assert_not_called()

    def test_attachment_modified_or_deleted(self):
        result = self.preview()
        path = Path(result['pdf'])
        path.write_bytes(b'%PDF-fake')
        with self.enabled(), self.assertRaises(ValueError):
            self.send(result)
        path.unlink()
        with self.enabled(), self.assertRaises(OSError):
            self.send(result)
        self.transport.assert_not_called()
        self.assertEqual(self.mail.get(self.po)['status'], 'Preview')

    def test_provider_error_is_unconfirmed_and_replay_blocked(self):
        result = self.preview()
        self.transport.side_effect = TimeoutError('secret service details')
        with self.enabled():
            sent = self.send(result)
            with self.assertRaises(ValueError):
                self.send(result)
            with self.assertRaises(ValueError):
                self.preview()
        self.assertEqual(sent['status'], 'Unconfirmed')
        self.assertNotIn('secret service details', sent['error'])
        self.transport.assert_called_once()

    def test_interrupted_sending_claim_blocks_replay(self):
        result = self.preview()
        self.assertTrue(self.mail.claim(self.po, result['approval']))
        with self.enabled(), self.assertRaises(ValueError):
            self.send(result)
        with self.assertRaises(ValueError):
            self.preview()
        self.assertEqual(n.status(self.mail, self.po)['status'], 'Sending')
        self.transport.assert_not_called()

    def test_concurrent_claim_has_only_one_winner(self):
        result = self.preview()
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _: self.mail.claim(self.po, result['approval']), range(2)))
        self.assertEqual(sorted(outcomes), [False, True])

    def test_failed_status_write_leaves_claim_blocked(self):
        result = self.preview()
        with self.enabled(), patch.object(self.mail, 'finish', side_effect=RuntimeError('disk error')):
            with self.assertRaises(RuntimeError):
                self.send(result)
        self.assertEqual(n.status(self.mail, self.po)['status'], 'Sending')
        with self.enabled(), self.assertRaises(ValueError):
            self.send(result)
        self.transport.assert_called_once()

    def test_provider_mismatch_is_unconfirmed(self):
        self.transport.return_value = 'SMTP'
        result = self.preview()
        with self.enabled():
            sent = self.send(result)
        self.assertEqual(sent['status'], 'Unconfirmed')
        self.transport.assert_called_once()

    def test_smtp_preview_and_send(self):
        self.transport.return_value = 'SMTP'
        with self.enabled(), patch.dict('os.environ', SUPPLIER_MAIL_PROVIDER='smtp',
                                          SMTP_HOST='smtp.example.test', SMTP_FROM='sender@example.test'):
            result = self.preview()
            self.assertEqual(result['provider'], 'SMTP')
            self.assertEqual(self.send(result)['status'], 'Accepted')
        self.transport.assert_called_once()

    def test_cli_status_no_erp_connection(self):
        result = self.preview()
        with patch('sys.argv', ['cli', 'email-status', self.po]), \
             patch.object(n, 'EmailOperations', return_value=self.mail), \
             patch.object(cli, 'ERPNext') as erp, patch('builtins.print') as display:
            cli.main()
        erp.assert_not_called()
        value = json.loads(display.call_args.args[0])
        self.assertEqual(value['status'], 'Preview')
        self.assertNotIn('approval', value)
        self.assertNotIn(result['approval'], display.call_args.args[0])

    def test_cli_send_unconfirmed_returns_nonzero(self):
        token = 'a' * 64
        with patch('sys.argv', ['cli', 'email-send', self.po, '--confirm', self.po, '--approval', token]), \
             patch.object(n, 'EmailOperations', return_value=self.mail), \
             patch.object(cli, 'Operations', return_value=self.operations), \
             patch.object(cli, 'ERPNext', return_value=self.api), \
             patch.object(n, 'send_email', return_value={'status': 'Unconfirmed'}) as send, \
             patch('builtins.print'), self.assertRaises(SystemExit) as error:
            cli.main()
        self.assertEqual(error.exception.code, 1)
        send.assert_called_once_with(self.api, self.operations, self.mail, self.po,
                                     approval=token, authorized=True)

    def test_cli_email_send_requires_exact_confirmation(self):
        with patch('sys.argv', ['cli', 'email-send', self.po]), \
             patch.object(cli, 'ERPNext') as erp, self.assertRaises(SystemExit):
            cli.main()
        erp.assert_not_called()
        self.transport.assert_not_called()


if __name__ == '__main__':
    unittest.main()
