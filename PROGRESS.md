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
