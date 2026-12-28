# LedgerMind — Milestone 1 (partial)

Base: baa8602. Frappe 16.67.0 / ERPNext 16.64.0, user-confirmed.
Submission transport implemented using POST /api/method/frappe.client.submit, with exact Decimal JSON tokens and disabled-by-default local authorization. Existing draft-only documents explicitly rejected. Six focused mocked tests passed (five new, one existing).

Not yet implemented: posting-compatible draft creation, accounting configuration verification, independent readback and durable reconciliation workflow. Do not enable automatic submission yet. No live writes performed. Full regression suite requires local environment verification.

## Milestone 1B
User reported 95/95 local tests passed and transport committed. Submitted reference ACC-PINV-2026-00034 and accounting masters inspected; Company read restored, invoice write/submit configured. Added separate posting draft service with explicit opt-in, master validation, exact totals, no rounding or stock movement, existing PO checks and readback. No UI or chatbot integration, no submission or email. Duplicate checks are process-local plus ERP lookups, not durable idempotency. Local tests still required; no live writes performed. POC FX and liability account require finance validation before production.

## Milestone 1C
User confirmed 101/101 tests and checkpoint ffda287. Added SQLite per-PO claim and stage tracking, persisted evidence and draft reference before submission, independent submitted readback including exact outstanding amount. Unknown outcomes and interrupted operations are blocked from replay; manual reconciliation tooling remains pending. No live writes or email. New tests require local execution. Keep both posting flags disabled until controlled testing.

## Milestone 1D
User confirmed 107/107 tests and pushed Milestone 1C. Added local CLI inspection, explicit PO confirmation for processing, and read-only ERP reconciliation using saved evidence and unique active bill reference. Stop all processing workers before reconciliation. Recovered drafts remain blocked from replay; no automatic resume or reset. No live writes performed. Local regression tests required before controlled testing.

## Milestone 1 — controlled live verification completed
User confirmed 111/111 local tests after fixing Databricks empty PO parameters (commit 7100f9f). The GRN source became available again; 5,059 qualifying rows were reported. One explicitly authorized local POC operation was submitted and independently read back: CF25/PO49028 → ACC-PINV-2026-00036, JOD 1,231.92 potential adjustment, grand total and outstanding both JOD -1,231.92, INR -160,149.60 company grand total, docstatus 1, no stock or PO/receipt billed updates, disabled rounding. Exactly one active bill was found. Both posting flags were reset to 0. No email was sent. POC FX/accounting treatment remains illustrative and requires finance validation before production.

## Milestone 2A — submitted debit note PDF export
Added read-only `python -m app.ledgermind.cli pdf "CF25/PO49028"`. Looks up a saved Submitted operation, verifies unique active ERPNext bill, exact reference, all 13 saved Databricks fields and posting totals/flags through the existing verifier, then writes a local POC summary under `instance/ledgermind/pdfs/`. Uses saved evidence rather than a fresh warehouse query. No new posting, submission, supplier creation, email, or operation state transition. Both write flags may remain disabled. Repeat export replaces the same file only after successful verification; an earlier PDF is not proof of current status. A later change to outstanding amount (including settlement) blocks export under the current strict verifier. The PDF identifies the illustrative FX and does not claim settlement or supplier acceptance. This is a summary, not ERPNext's official print format.

Tests: 12 focused mocked tests and 123 total Python tests passed in the assistant's Python 3.12 environment. User's Windows regression and live read-only PDF verification are pending. Next: after successful PDF verification, design separately authorized internal test email for submitted POC records, with a distinct preview and delivery tracking. No automated supplier contact yet.

User confirmed Windows regression 123/123 after resolving both sides of the path comparisons (Windows short/long paths), and successful live PDF generation/opening for ACC-PINV-2026-00036. Milestone 2A committed and pushed; no new ERPNext writes were needed.

## Milestone 2B — separately authorized submitted debit note internal test email
Added `email-preview`, `email-send`, and `email-status` CLI actions. The preview verifies the saved Submitted operation and ERPNext again, creates a fresh summary in `instance/ledgermind/email-previews/`, stores recipient/provider, fixed plain-text message, document fingerprint and attachment SHA-256 in `instance/ledgermind-email.sqlite3`, and issues a ten-minute approval token. Replacing a preview invalidates its old token. Sending requires `LEDGERMIND_EMAIL_SEND=1`, exact PO confirmation, the matching token, current recipient/provider and document revalidation, and matching PDF bytes. Uses the existing internal-test-only Outlook (Microsoft Graph) or SMTP transport. No external supplier contact, auto-send, actual posting, or chatbot/UI changes. Both posting flags remain disabled.

SQLite atomically claims a single send attempt per PO. Provider success is recorded as Accepted (not inbox delivery); exceptions or unexpected outcomes are Unconfirmed. Interrupted Sending, Unconfirmed and Accepted attempts block automatic replay, including after restart. Inspect email-status and Sent Items before taking any further action; no reset/resend or delivery reconciliation automation is included. Keep the local operation database, email database, and preview files. Do not share approval token or private test recipient. A changed outstanding amount still blocks export/send. The message is fixed, not AI-generated or editable in this CLI.

Tests: 18 focused mocked tests and 141 total Python tests passed in the assistant's Python 3.12 environment. User Windows regression and authorized live internal mailbox test remain pending. No actual email sent by assistant. Next after testing: bounded batch processing and dashboard integration (order to be confirmed).
