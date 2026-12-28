import base64
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app.ledgermind import batch_notifications as bn, cli, notifications as n
from app.notifications import email
from tests import test_ledger_batch_notifications


class OutlookTransportDiagnostics(unittest.TestCase):
    def setUp(self):
        self.files = [('one.pdf', b'%PDF-1'), ('two.pdf', b'%PDF-2')]
        self.enterContext(patch.dict('os.environ', INTERNAL_TEST_DOMAIN='example.test',
                                    SUPPLIER_TEST_EMAIL='review@example.test',
                                    SUPPLIER_MAIL_PROVIDER='outlook'))
        self.run = self.enterContext(patch.object(email.subprocess, 'run'))

    def test_validate_only_payload_and_account_result(self):
        self.run.return_value = Mock(returncode=0, stdout=(
            b'WARNING: ignored locally\r\nLM_OUTLOOK_VALIDATED '
            b'{"status":"Validated","attachment_count":2,"account_matches":true,'
            b'"delegated_mail_send":true,"send_attempted":false}\r\n'))
        result = email.diagnose_outlook('review@example.test', 'subject', 'body', files=self.files)
        self.assertEqual(result['status'], 'Validated')
        self.assertIs(result['send_attempted'], False)
        self.assertEqual(result['attachment_count'], 2)
        command = self.run.call_args.args[0]
        self.assertEqual(command[-1], '-ValidateOnly')
        payload = json.loads(self.run.call_args.kwargs['input'])
        self.assertEqual([(v['name'], base64.b64decode(v['content'])) for v in payload['attachments']], self.files)
        self.run.assert_called_once()

    def test_real_send_does_not_use_validate_only(self):
        self.run.return_value = Mock(returncode=0)
        self.assertEqual(email.send('SUPPLIER', 'review@example.test', 'subject', 'body', files=self.files),
                         'Microsoft Graph')
        self.assertNotIn('-ValidateOnly', self.run.call_args.args[0])

    def test_graph_status_and_auth_error_are_sanitized(self):
        for code, stderr, expected in [
            (12, b'private details: do not echo\nLM_OUTLOOK stage=graph_send http=400\r\n',
             'stage=graph_send; exit=12; http=400'),
            (10, b'LM_OUTLOOK stage=auth aadsts=AADSTS50076\n',
             'stage=auth; exit=10; aadsts=AADSTS50076'),
            (11, b'LM_OUTLOOK stage=context\n', 'stage=context; exit=11'),
            (10, b'LM_OUTLOOK stage=payload\n', 'stage=payload; exit=10'),
            (1, b'Raw potentially secret content', 'stage=unknown; exit=1'),
        ]:
            self.run.return_value = Mock(returncode=code, stderr=stderr)
            with self.subTest(code=code), self.assertRaises(email.OutlookError) as exc:
                email.send('SUPPLIER', 'review@example.test', 'subject', 'body', files=self.files)
            reason = email.failure_reason(exc.exception)
            self.assertIn(expected, reason)
            self.assertNotIn('private', reason)
            self.assertNotIn('secret', reason)
        self.assertNotIn('raw token', email.failure_reason(email.OutlookError(
            'private message', diagnostic='stage=auth; raw token')))

    def test_process_timeout_does_not_claim_no_send(self):
        self.run.side_effect = subprocess.TimeoutExpired('private command', 240)
        with self.assertRaises(email.OutlookError) as exc:
            email.send('SUPPLIER', 'review@example.test', 'subject', 'body', files=self.files)
        self.assertIn('stage=process; timeout', email.failure_reason(exc.exception))
        self.assertNotIn('private command', str(exc.exception))

    def test_timeout_retains_last_bounded_stage(self):
        self.run.side_effect = subprocess.TimeoutExpired('private command', 240, stderr=(
            b'LM_OUTLOOK stage=module\nLM_OUTLOOK stage=auth\nprivate auth detail'))
        with self.assertRaises(email.OutlookError) as exc:
            email.diagnose_outlook('review@example.test', 'subject', 'body', files=self.files)
        self.assertIn('stage=auth; timeout', email.failure_reason(exc.exception))
        self.assertNotIn('private', str(exc.exception))

    def test_bad_diagnostic_response_fails_closed(self):
        for value in ('{}', '{"status":"Validated","attachment_count":1,"account_matches":true,'
                           '"delegated_mail_send":true,"send_attempted":false}',
                      '{"status":"Validated","attachment_count":2,"account_matches":true,'
                           '"delegated_mail_send":true,"send_attempted":true}'):
            with self.subTest(value=value):
                self.run.return_value = Mock(returncode=0, stdout='LM_OUTLOOK_VALIDATED '+value)
                with self.assertRaises(email.OutlookError):
                    email.diagnose_outlook('review@example.test', 'subject', 'body', files=self.files)

    def test_diagnostic_refuses_external_address(self):
        with self.assertRaises(ValueError):
            email.diagnose_outlook('other@example.test', 'subject', 'body', files=self.files)
        self.run.assert_not_called()


class BatchDiagnosticTests(unittest.TestCase):
    def setUp(self):
        fx = test_ledger_batch_notifications.BatchNotificationTests()
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        self.fx = fx
        fx.complete()
        self.preview = fx.preview()
        fx.transport.side_effect = email.OutlookError('secret detail', diagnostic='stage=graph_send; exit=12; http=400')
        with fx.enabled():
            self.sent = fx.send(self.preview)
        self.assertEqual(self.sent['status'], 'Unconfirmed')
        self.diagnose = self.enterContext(patch.object(email, 'diagnose_outlook', return_value=dict(
            status='Validated', provider='Microsoft Graph', attachment_count=2, send_attempted=False)))

    def invoke(self):
        return bn.diagnose_email(self.fx.mail, self.fx.batch_id, self.fx.supplier_id,
                                 directory=self.fx.directory)

    def test_stage_persisted_and_original_state_unchanged(self):
        fx = self.fx
        self.assertIn('http=400', self.sent['error'])
        self.assertNotIn('secret detail', self.sent['error'])
        before = fx.mail.get_group(fx.batch_id, fx.supplier_id)
        members = [fx.mail.get(item['po']) for item in self.preview['attachments']]
        result = self.invoke()
        self.assertEqual(result['status'], 'Validated')
        self.assertEqual(result['recorded_email_status'], 'Unconfirmed')
        self.assertFalse(result['send_attempted'])
        self.assertEqual(before, fx.mail.get_group(fx.batch_id, fx.supplier_id))
        self.assertEqual(members, [fx.mail.get(item['po']) for item in self.preview['attachments']])
        self.diagnose.assert_called_once_with(self.preview['address'], self.preview['subject'],
            self.preview['body'], files=[(i['attachment'], Path(i['pdf']).read_bytes())
                                        for i in self.preview['attachments']])
        fx.transport.assert_called_once()  # Original attempt only.
        with fx.enabled(), self.assertRaises(ValueError):
            fx.send(self.preview)

    def test_diagnostic_failure_sanitized_and_no_replay(self):
        self.diagnose.side_effect = email.OutlookError('private detail', diagnostic='stage=auth; exit=10; aadsts=AADSTS50076')
        result = self.invoke()
        self.assertEqual(result['status'], 'Diagnostic failed')
        self.assertIn('AADSTS50076', result['error'])
        self.assertNotIn('private detail', result['error'])
        self.assertEqual(self.fx.mail.get_group(self.fx.batch_id, self.fx.supplier_id)['status'], 'Unconfirmed')
        self.fx.transport.assert_called_once()

    def test_flags_recipient_and_attachment_tamper_block_diagnosis(self):
        with self.fx.enabled(), self.assertRaises(ValueError):
            self.invoke()
        with patch.dict('os.environ', SUPPLIER_TEST_EMAIL='other@example.test'), self.assertRaises(ValueError):
            self.invoke()
        Path(self.preview['attachments'][0]['pdf']).write_bytes(b'%PDF-changed')
        with self.assertRaises(ValueError):
            self.invoke()
        self.diagnose.assert_not_called()

    def test_cli_diagnostic_no_erp_or_send_and_nonzero_on_failure(self):
        fx = self.fx
        args = ['cli', 'batch-email-diagnose', fx.batch_id, '--supplier-id', fx.supplier_id]
        with patch('sys.argv', args), patch.object(bn, 'BatchEmails', return_value=fx.mail), \
             patch.object(cli, 'ERPNext') as erp, patch.object(bn, 'diagnose_email', return_value={
                 'status': 'Diagnostic failed', 'send_attempted': False}) as diagnostic, patch('builtins.print'):
            with self.assertRaises(SystemExit) as error:
                cli.main()
            self.assertEqual(error.exception.code, 1)
            diagnostic.assert_called_once_with(fx.mail, fx.batch_id, fx.supplier_id)
            erp.assert_not_called()
        fx.transport.assert_called_once()


if __name__ == '__main__':
    unittest.main()
