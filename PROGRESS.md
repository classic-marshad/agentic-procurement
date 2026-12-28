# LedgerMind — Milestone 1 (partial)

Base: baa8602. Frappe 16.67.0 / ERPNext 16.64.0, user-confirmed.
Submission transport implemented using POST /api/method/frappe.client.submit, with exact Decimal JSON tokens and disabled-by-default local authorization. Existing draft-only documents explicitly rejected. Six focused mocked tests passed (five new, one existing).

Not yet implemented: posting-compatible draft creation, accounting configuration verification, independent readback and durable reconciliation workflow. Do not enable automatic submission yet. No live writes performed. Full regression suite requires local environment verification.
