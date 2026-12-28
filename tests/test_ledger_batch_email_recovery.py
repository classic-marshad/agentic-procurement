import json
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from app.ledgermind import batch_email_recovery as r, batch_notifications as bn, cli, notifications as n
from tests import test_ledger_batch_notifications


class BatchRecoveryTests(unittest.TestCase):
    def setUp(self):
        fx = test_ledger_batch_notifications.BatchNotificationTests()
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        self.fx = fx
        fx.complete()
        fx.mail = r.RecoveryEmails(fx.mail.path)
        self.mail = fx.mail
        self.initial = fx.preview()
        fx.transport.side_effect = TimeoutError('unknown delivery')
        with fx.enabled():
            first = fx.send(self.initial)
        self.assertEqual(first['status'], 'Unconfirmed')
        fx.transport.reset_mock()
        fx.transport.side_effect = None
        fx.transport.return_value = 'Microsoft Graph'

    def prepare(self, **kwargs):
        fx = self.fx
        options = dict(authorized=True, mailbox_checked=True, accept_duplicate_risk=True, directory=fx.directory)
        options.update(kwargs)
        return r.prepare(fx.api, fx.operations, fx.plans, fx.runs, self.mail,
                         fx.batch_id, fx.supplier_id, **options)

    def send(self, preview, **kwargs):
        fx = self.fx
        options = dict(authorized=True, mailbox_checked=True, accept_duplicate_risk=True,
                       directory=fx.directory, approval=preview['approval'])
        options.update(kwargs)
        return r.send(fx.api, fx.operations, fx.plans, fx.runs, self.mail,
                      fx.batch_id, fx.supplier_id, **options)

    def status(self):
        return r.status(self.mail, self.fx.batch_id, self.fx.supplier_id)

    def test_preview_preserves_original_claims_and_bytes(self):
        fx = self.fx
        group = self.mail.get_group(fx.batch_id, fx.supplier_id)
        members = [self.mail.get(item['po']) for item in self.initial['attachments']]
        preview = self.prepare()
        self.assertEqual(preview['original_status'], 'Unconfirmed')
        self.assertNotEqual(preview['approval'], self.initial['approval'])
        self.assertEqual([i['attachment_sha256'] for i in preview['attachments']],
                         [i['attachment_sha256'] for i in self.initial['attachments']])
        self.assertEqual(self.mail.get_group(fx.batch_id, fx.supplier_id), group)
        self.assertEqual(members, [self.mail.get(item['po']) for item in self.initial['attachments']])
        self.assertIn('non-delivery is not proven', preview['acknowledgement'])
        self.assertEqual(self.status()['recovery_attempt_count'], 0)
        self.assertNotIn(preview['approval'], json.dumps(self.status()))
        self.assertNotIn(self.initial['approval'], json.dumps(self.status()))
        fx.transport.assert_not_called()
        fx.no_writes()

    def test_one_approved_recovery_preserves_original_audit(self):
        fx = self.fx
        preview = self.prepare()
        with fx.enabled():
            result = self.send(preview)
            with self.assertRaises(ValueError):
                self.send(preview)
            with self.assertRaises(ValueError):
                fx.send(self.initial)
            with self.assertRaises(ValueError):
                n.send_email(fx.api, fx.operations, self.mail, fx.po, approval=self.initial['approval'],
                             authorized=True, directory=fx.directory)
        self.assertEqual(result['status'], 'Accepted')
        self.assertEqual(result['original_attempt']['status'], 'Unconfirmed')
        self.assertEqual(result['current_notification_status'], 'Accepted')
        self.assertEqual(result['recovery_attempt_count'], 1)
        for item in preview['attachments']:
            self.assertEqual(n.status(self.mail, item['po'])['status'], 'Accepted')
        fx.transport.assert_called_once_with('SUPPLIER', self.initial['address'], self.initial['subject'],
            self.initial['body'], files=[(i['attachment'], Path(i['pdf']).read_bytes()) for i in self.initial['attachments']])
        self.assertEqual(r.status(r.RecoveryEmails(self.mail.path), fx.batch_id, fx.supplier_id), result)
        with self.assertRaises(ValueError):
            self.prepare()
        fx.no_writes()

    def test_acknowledgements_and_flags_required(self):
        fx = self.fx
        for key in ('authorized', 'mailbox_checked', 'accept_duplicate_risk'):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.prepare(**{key:False})
        preview = self.prepare()
        with self.assertRaises(ValueError):
            self.send(preview)
        with fx.enabled():
            for key in ('authorized', 'mailbox_checked', 'accept_duplicate_risk'):
                with self.assertRaises(ValueError):
                    self.send(preview, **{key:False})
            for flag in bn.POSTING_FLAGS:
                with patch.dict('os.environ', {flag:'1'}), self.assertRaises(ValueError):
                    self.send(preview)
        fx.transport.assert_not_called()

    def test_wrong_expired_replaced_approval(self):
        fx = self.fx
        first = self.prepare()
        with fx.enabled():
            with self.assertRaises(ValueError):
                self.send(first, approval=self.initial['approval'])
            with patch.object(r, 'time', return_value=self.mail.get_recovery(fx.batch_id, fx.supplier_id)['expires']+1):
                with self.assertRaises(ValueError):
                    self.send(first)
        newer = self.prepare()
        self.assertNotEqual(first['approval'], newer['approval'])
        with fx.enabled(), self.assertRaises(ValueError):
            self.send(first)
        fx.transport.assert_not_called()

    def test_group_must_be_unconfirmed_and_all_members_match(self):
        fx = self.fx
        with sqlite3.connect(self.mail.path) as db:
            db.execute("UPDATE batch_emails SET status='Sending' WHERE batch_id=?", (fx.batch_id,))
        with self.assertRaises(ValueError):
            self.prepare()
        with sqlite3.connect(self.mail.path) as db:
            db.execute("UPDATE batch_emails SET status='Unconfirmed' WHERE batch_id=?", (fx.batch_id,))
            db.execute("UPDATE submitted_emails SET status='Accepted' WHERE po=?", (fx.po,))
        with self.assertRaises(ValueError):
            self.prepare()
        fx.transport.assert_not_called()

    def test_member_changed_after_review_blocks_entire_claim(self):
        fx = self.fx
        preview = self.prepare()
        with sqlite3.connect(self.mail.path) as db:
            db.execute("UPDATE submitted_emails SET error='different' WHERE po=?", (fx.po,))
        with fx.enabled(), self.assertRaises(ValueError):
            self.send(preview)
        self.assertEqual(self.status()['status'], 'Preview')
        self.assertEqual(bn.status(self.mail, fx.batch_id, fx.supplier_id)['status'], 'Unconfirmed')
        fx.transport.assert_not_called()

    def test_changed_recipient_document_attachment_prevents_send(self):
        fx = self.fx
        preview = self.prepare()
        with fx.enabled(), patch.dict('os.environ', SUPPLIER_TEST_EMAIL='other@example.test'):
            with self.assertRaises(ValueError):
                self.send(preview)
        ref = preview['attachments'][0]['reference']
        with fx.enabled(), patch.dict(fx.fx.docs[ref], {'modified':'later'}):
            with self.assertRaises(ValueError):
                self.send(preview)
        Path(preview['attachments'][1]['pdf']).write_bytes(b'%PDF-changed')
        with fx.enabled(), self.assertRaises(ValueError):
            self.send(preview)
        fx.transport.assert_not_called()

    def test_second_uncertain_attempt_never_retries(self):
        fx = self.fx
        preview = self.prepare()
        fx.transport.side_effect = TimeoutError('unknown result')
        with fx.enabled():
            result = self.send(preview)
            self.assertEqual(result['status'], 'Unconfirmed')
            self.assertEqual(result['recovery_attempt_count'], 1)
            with self.assertRaises(ValueError):
                self.send(preview)
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual(self.status()['original_attempt']['status'], 'Unconfirmed')
        fx.transport.assert_called_once()

    def test_interrupted_claim_and_result_write_failure_block_replay(self):
        fx = self.fx
        preview = self.prepare()
        with fx.enabled():
            with patch.object(self.mail, 'finish_recovery', side_effect=sqlite3.OperationalError('disk failed')):
                with self.assertRaises(sqlite3.OperationalError):
                    self.send(preview)
            self.assertEqual(self.status()['status'], 'Sending')
            self.assertEqual(self.status()['current_notification_status'], 'Sending')
            with self.assertRaises(ValueError):
                self.send(preview)
        with self.assertRaises(ValueError):
            self.prepare()
        for item in preview['attachments']:
            self.assertEqual(n.status(self.mail, item['po'])['status'], 'Sending')
        fx.transport.assert_called_once()

    def test_concurrent_recovery_claim_one_winner(self):
        fx = self.fx
        preview = self.prepare()
        saved = json.loads(self.mail.get_recovery(fx.batch_id, fx.supplier_id)['original'])
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _: self.mail.claim_recovery(
                fx.batch_id, fx.supplier_id, preview['approval'], saved), range(2)))
        self.assertEqual(sorted(outcomes), [False, True])
        self.assertEqual(self.status()['status'], 'Sending')
        fx.transport.assert_not_called()

    def test_cli_explicit_confirm_and_both_acknowledgements(self):
        fx = self.fx
        base = ['cli', 'batch-email-recovery-preview', fx.batch_id, '--supplier-id', fx.supplier_id]
        for extra in ([], ['--confirm', fx.batch_id, '--mailbox-checked'],
                      ['--confirm', 'wrong', '--mailbox-checked', '--accept-duplicate-risk']):
            with patch('sys.argv', base+extra), patch.object(cli, 'ERPNext') as erp:
                with self.assertRaises(SystemExit):
                    cli.main()
                erp.assert_not_called()
        fx.transport.assert_not_called()

    def test_cli_dispatch_and_unconfirmed_exit_code(self):
        fx = self.fx
        args = [fx.batch_id, '--supplier-id', fx.supplier_id, '--confirm', fx.batch_id,
                '--mailbox-checked', '--accept-duplicate-risk']
        token = 'a'*64
        with patch.object(cli, 'Operations', return_value=fx.operations), \
             patch.object(bn.batches, 'BatchPlans', return_value=fx.plans), \
             patch.object(bn.execution, 'BatchRuns', return_value=fx.runs), \
             patch.object(r, 'RecoveryEmails', return_value=self.mail), \
             patch.object(cli, 'ERPNext', return_value=fx.api), \
             patch.object(r, 'prepare', return_value={'status':'Preview'}) as prepare, \
             patch.object(r, 'send', return_value={'status':'Unconfirmed'}) as send, \
             patch('builtins.print'):
            with patch('sys.argv', ['cli', 'batch-email-recovery-preview', *args]):
                cli.main()
            prepare.assert_called_once_with(fx.api, fx.operations, fx.plans, fx.runs, self.mail,
                fx.batch_id, fx.supplier_id, authorized=True, mailbox_checked=True, accept_duplicate_risk=True)
            with patch('sys.argv', ['cli', 'batch-email-recovery-send', *args, '--approval', token]):
                with self.assertRaises(SystemExit) as error:
                    cli.main()
                self.assertEqual(error.exception.code, 1)
            send.assert_called_once_with(fx.api, fx.operations, fx.plans, fx.runs, self.mail,
                fx.batch_id, fx.supplier_id, approval=token, authorized=True, mailbox_checked=True,
                accept_duplicate_risk=True)

    def test_cli_status_offline_and_no_tokens(self):
        fx = self.fx
        preview = self.prepare()
        args = ['cli', 'batch-email-recovery-status', fx.batch_id, '--supplier-id', fx.supplier_id]
        with patch('sys.argv', args), patch.object(r, 'RecoveryEmails', return_value=self.mail), \
             patch.object(cli, 'ERPNext') as erp, patch('builtins.print') as display:
            cli.main()
            value = display.call_args.args[0]
            self.assertNotIn(preview['approval'], value)
            self.assertNotIn(self.initial['approval'], value)
            erp.assert_not_called()

if __name__ == '__main__':
    unittest.main()
