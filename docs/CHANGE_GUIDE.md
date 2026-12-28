# LedgerMind POC: Where to Change Queries and Behavior

## LedgerMind configuration and extension

The LedgerMind dashboard is the main route `/`; its internal endpoints are in `app/ledgermind/api.py`. LedgerMind itself needs no access token. Keep the local journal at `instance/ledgermind.sqlite3` or set `LEDGERMIND_DB` to another protected local path. Do not commit that database or any real-case fixture.

Change warehouse selection and financial logic only after reviewing `app/databricks/queries.py`, `app/databricks/client.py`, and the Decimal checks in `app/ledgermind/workflow.py`. ERPNext draft rules remain in `app/erpnext/debit_note.py` and `app/erpnext/poc.py`; do not add posting or submission to either route. Recipient restrictions remain in `app/notifications/email.py`. PDF evidence is in `app/notifications/attachment.py`. To adjust approval expiry or scan bounds, update `app/ledgermind/workflow.py` and the corresponding tests.

Run `.\.venv\Scripts\python.exe -m unittest discover -s tests -q` for backend regression tests and `node --check static/ledger/app.js` for dashboard syntax. Source and mail services must be mocked in automated tests. The preexisting `test_poc.PocTests.test_list_and_approve` assertion expected 18 columns while the implementation returns 12; the test now verifies that row and header lengths agree and that the recovery column is present.

This is the maintenance handoff for the current local proof of concept. Use it when a report definition, source view, business rule, chat route, or integration setting needs to change. The [architecture document](PROJECT_ARCHITECTURE.md) explains the full system; this guide identifies the edit points and the checks to run afterward.

## 1. Start with the kind of change

| What you want to change | Primary file | Also inspect |
| --- | --- | --- |
| Which CF25 POs qualify as overbilling candidates | `app/databricks/queries.py` (`_CASES`) | `app/erpnext/poc.py`, `chat.py`, `tests/test_poc.py`, `tests/test_unlinked_candidates.py` |
| How candidate rows are sorted or paged | `app/databricks/queries.py` (`OVERBILLING_SQL`) | `app/databricks/client.py`, `chat.py` (`unlinked_overbilling_cases`), pagination tests |
| Supplier ranking or percentage ranges | `app/databricks/queries.py` (`SUPPLIER_SQL`, `PERCENTAGE_*_SQL`) | `chat.py` (`model_tool`, `lookup`), `tests/test_semantic_tools.py` |
| Invoice, item, GRN, or derived-rate details | `app/databricks/queries.py` (`DETAIL_SQL`) | `app/databricks/client.py` (`invoice_details`), `chat.py` (`warehouse_details`, `verify_warehouse`) |
| The default invoice-reference or receipt-reference list | `chat.py` (`warehouse_invoices`, `warehouse_receipts`) | `app/databricks/analytics.py`, `tests/test_chat.py` |
| Which Databricks views and functions an AI-proposed SELECT may use | `app/databricks/analytics.py` | `tests/test_read_only_analytics.py`, `app/agent.py` tool guidance |
| Database connection or warehouse credentials | `.env` and `app/config.py` | `app/databricks/client.py`, `.env.example` |
| Default Databricks versus explicit ERPNext routing | `chat.py` (`requested_source`, `model_tool`, `route`, `list_request`, `lookup`) | `app/agent.py` prompt/tool descriptions, routing tests |
| Exact ERPNext absence or duplicate checks | `chat.py` (`_active_erpnext_reference`, `exclude_linked_po_rows`) | `app/erpnext/client.py`, `app/erpnext/poc.py`, `tests/test_unlinked_candidates.py` |
| Invoice-linked draft eligibility or return payload | `app/erpnext/debit_note.py` | `chat.py` (`review_invoice`, `approval`, `verify_warehouse`), `tests/test_debit_note.py`, `tests/test_po_flow.py` |
| Standalone CF25 POC eligibility or payload | `app/erpnext/poc.py` | `app/erpnext/fields.py`, `app/erpnext/client.py`, `tests/test_poc.py` |
| ERPNext custom fields | `app/erpnext/fields.py` | `app/erpnext/poc.py`, `app/notifications/attachment.py`, ERPNext site metadata |
| Email recipient, preview, validation, or sending | `app/notifications/email.py` | `chat.py` (`supplier_email`, email endpoints), `attachment.py`, `tests/test_chat.py` |
| Browser table labels, buttons, or interaction | `chat.py` response `columns` and `static/` files | Browser tests and `static/index.html` cache version |

The two source views themselves live in Databricks. Changing a view definition or granting access is a Databricks administration task; changing SQL in this repository changes only how the app reads those views.

## 2. Standard Databricks queries

### Candidate base query

`app/databricks/queries.py` defines `_CASES`, the shared candidate SQL. It reads `dbw_lakehouse_we_uat.platinum.vw_rpt_ap`. The current predicate requires:

1. PO starts with `CF25`.
2. Positive PO quantity and positive source PO value.
3. Ordered and invoiced quantities match; received quantity is verified later from the purchase report.
4. Invoice value exceeds PO value in both source and JOD columns.
5. Net potential recovery in JOD is positive.

The main calculations are:

```text
gross JOD = COALESCE(paid_value_JOD, 0) + COALESCE(AP_Value_JOD, 0)
prior adjustment JOD = COALESCE(AdjustedDN_JOD, 0)
net potential recovery JOD = gross JOD - prior adjustment JOD
overbilling percent = 100 * gross JOD / po_total_value_JOD
```

`AP_Value_JOD` is negative in the current report convention. `invoice_value - po_total_value` is an eligibility filter, not the recovery calculation; the JOD recovery remains gross less prior adjustments. If Databricks changes sign conventions or field meaning, update the SQL, explanatory text, POC checks, and tests together.

The dashboard Process path lives in `app/ledgermind/processing.py`, with persistent runs and stages in `store.py`, session/CSRF routes in `api.py`, submission and submitted-PDF transport in `app/erpnext/client.py`, and the deterministic internal notice in `app/notifications/email.py`. It is off unless `LEDGERMIND_AUTO_PROCESS=1` and ERPNext and the authorized test mailbox are local POC ready. Standalone demo drafts in `poc.py` cannot enter this path because they have no real original ERPNext invoice and use illustrative accounting values.

`OVERBILLING_SQL` adds ordering and `LIMIT :limit OFFSET :offset_rows` to `_CASES`. `SUPPLIER_SQL` groups shared candidates. `PERCENTAGE_PO_SQL` and `PERCENTAGE_SUPPLIER_SQL` apply percentage limits to individual POs; supplier aggregation follows that filter. `DETAIL_SQL` joins the candidate set to `vw_rpt_purchase_report` and computes a derived invoice unit rate only when one matching purchase-report line passes the consistency checks.

### Query execution and cache

`app/databricks/client.py` binds named parameters to the fixed SQL. `get_overbilling_cases` uses a 30-second in-process cache only for an unfiltered first page. Exact PO, supplier-filtered, and offset queries are not cached. Approval paths fetch an exact PO and recheck ERPNext live. When adding a SQL parameter, add it both to the query and the parameter dictionary in the calling function. Bind values through the connector; do not splice user text into SQL.

For example, to add a business filter to the standard candidates:

1. Add the predicate to `_CASES` and decide whether it applies to all candidate uses or only one specialized report.
2. If it needs a new input, add a named SQL parameter and bind it in `app/databricks/client.py`.
3. If the model may request that input, add it to `app/agent.py`'s schema and argument validation; pass it through `chat.py`'s `model_tool`.
4. Update result wording so the UI states the filter accurately.
5. Update tests with a qualifying and a non-qualifying row.

A fixed SQL edit should preserve exact PO identity and the JOD unit labels. The result fields used by `chat.py` and the 13 POC custom fields are part of an internal interface; renaming one requires updating its consumers. A single view schema change can affect SQL, POC validation, model dataset description, and PDF content.

## 3. Default invoices, receipts, and ad hoc SELECT

The default invoice and receipt lists are SQL strings in `chat.py`: `warehouse_invoices` reads invoice references, and `warehouse_receipts` reads GRN references from `vw_rpt_purchase_report`. They validate a 1-50 limit, run `select_rows`, then filter rows through `exclude_linked_po_rows`. These are reference lists, not full ERPNext invoice or receipt documents. If you change their selected columns, update the output column labels and the `po_number` index used for exact ERPNext filtering.

The `query_dataset` model tool is a different path. `app/databricks/analytics.py` holds the two-view catalog, column descriptions, approved SQL functions, parser checks, and 50-row result wrapper. `app/agent.py` tells Groq when to use that tool. This path supports read-only exploratory questions; it is never a debit-note eligibility decision. The validator accepts one SELECT only, blocks writes and unapproved tables/functions, and returns at most 50 rows. Add a new source view only after reviewing the allowlist, data sensitivity, model description, and tests. Grant the Databricks token only the access it needs.

## 4. ERPNext absence and source policy

The default PO list first reads candidate Databricks rows, then `chat.py` checks each exact PO against ERPNext. `_active_erpnext_reference` checks for an active exact PO, source-PO invoice/custom field, linked invoice, or POC reference. `exclude_linked_po_rows` applies that check to rows. `unlinked_overbilling_cases` scans ranked candidates until it has enough qualifying absent rows or reaches its scan bound. It returns uncertainty if ERPNext cannot be checked; failure must not be interpreted as absence.

`requested_source` detects an explicit ERP/ERPNext request. `model_tool`, `route`, `list_request`, and `lookup` enforce the policy: ordinary purchase-data questions use Databricks; full ERPNext PO/invoice/receipt reads require an explicit source request; debit-note document lists require ERPNext. `app/agent.py` repeats this policy in tool descriptions and the system instruction. A source-policy change therefore needs both the deterministic routes and the model-facing text updated, with tests for model-enabled and keyword modes. Editing only the prompt is insufficient because server routing can override a tool call.

`app/erpnext/client.py` contains REST resource access, exact document lookups, recent lists, Supplier matching, and POC setup checks. `app/mapping.py` handles cross-system document references and follow-up selections. Do not match a CF25 PO to an ERPNext document on supplier or amount alone; an exact source reference and supplier validation are required.

## 5. Draft rules and action boundaries

### Invoice-linked path

`app/erpnext/debit_note.py` owns the single-line invoice/PO/receipt comparison, positive unit-price difference, adjustment check, return payload, and readback. `chat.py` supplies the preview/resume graph and an additional Databricks check for a linked CF25 case. If you modify the price rule, revisit the preview wording and the negative return total. Keep `docstatus = 0` and `update_stock = 0` for this POC.

### Standalone local POC path

`app/erpnext/poc.py` owns the CF25 snapshot, business checks, duplicate guard, demo Company/Account/Item, supplier creation, payload, and readback. `app/erpnext/fields.py` defines 13 copied evidence fields. `app/notifications/attachment.py` and `email.py` depend on those fields. A new or renamed field has to be installed in the local ERPNext site and then reflected in snapshot, payload, verification, PDF, and tests. The local POC's `130 INR/JOD` is illustrative; replacing it for real accounting requires a defined currency and FX policy, not a simple code edit.

The approval mechanics are in `chat.py`: LangGraph `interrupt`, a ten-minute pending token, `Command(resume=...)`, and a live recheck after approval. The model cannot approve through its tools. A new question invalidates the pending draft decision. Draft POST followed by failed readback is reported as unconfirmed; inspect ERPNext before retrying. Do not remove this behavior when changing queries.

## 6. Presentation, email, and configuration

Result tables are constructed in `chat.py` as `columns` and `rows`. The browser renders them in `static/chat.js` and styles them in `static/chat.css`. The page shell is `static/index.html`; change its asset query version if clients need to refresh cached JavaScript or CSS. `static/history.js` and `static/voice.js` manage saved chats and dictation. Change a field's label in both the backend response and explanatory documentation, so a source-basis amount is not mistaken for JOD.

Mail logic is in `app/notifications/email.py`; `chat.py` owns the separate email preview, PDF view, AI wording improvement, and send approval endpoints. The internal test recipient comes from `.env`, not a chat message or supplier record. The sender cannot edit recipient or attachment through the UI. Keep the exact PO, draft ID, amount, and unposted status checks if you change email text. `app/notifications/send_outlook.ps1` handles the Windows Microsoft Graph path. SMTP/TLS is the other provider.

`.env` holds local credentials and is git-ignored. `.env.example` documents variable names and safe placeholder values. `app/config.py` validates Databricks connection settings. For a new warehouse host or token, edit `.env`; no source-code change is needed. For a different catalog/schema, change the hard-coded source names in `queries.py`, the allowlist and dataset description in `analytics.py`, and any inline list SQL in `chat.py`. Confirm the account has read access to the new views. ERPNext URL and token changes also belong in `.env`.

## 7. Verification checklist for a change

1. State the expected business result, including source, PO grain, currency, count limit, and whether the result is a candidate or an ERPNext document.
2. Edit the smallest relevant query or rule. Preserve parameter binding, exact references, and the separate approval boundary.
3. Update the output label/text, model tool description, `.env.example`, README, or architecture guide if the user-visible behavior changed.
4. Add or update a focused test with both a passing and a blocked/ambiguous case. Mock external services for unit tests; do not create live drafts in the test suite.
5. Run the checks below. For a live warehouse or ERPNext change, perform a read-only smoke test with known reference IDs before any local demo draft review.
6. For an action-flow change, use a local ERPNext demo and an internal test mailbox. Confirm the created draft remains unposted and inspect it in ERPNext. A live service or mailbox test is separate from the mocked suite.

```powershell
cd C:\Projects\agentic-procurement
.\.venv\Scripts\python.exe -m unittest discover -s tests -q
node tests/voice.test.cjs
node --check static/chat.js
git diff --check
```

### Recommended tests by area

| Area | Test files |
| --- | --- |
| Candidate selection, exact absence, paging | `test_unlinked_candidates.py`, `test_poc.py` |
| Price/draft safety | `test_debit_note.py`, `test_po_flow.py` |
| Model tools, routing, failover | `test_semantic_tools.py`, `test_chat.py`, `test_model_failover.py` |
| SELECT validator | `test_read_only_analytics.py` |
| Cache behavior | `test_databricks_cache.py` |
| Optional live Databricks connection diagnostic | `test_databricks_connection.py` (run directly; it is not part of unittest discovery) |
| History, context, UI voice | `test_context.py`, `test_chat.py`, `voice.test.cjs` |

Tests use mocks for most Databricks, ERPNext, Groq, and email calls. They establish code behavior but cannot prove that a remote view exists, a credential works, a currency convention is still correct, or mail reaches an inbox.

## 8. POC handoff status

The POC is complete as a local demonstration of read-only procurement analysis, explicit review, unposted debit-note draft creation, and internal test email. The [README](../README.md) gives run instructions, the [project guide](../PROJECT_GUIDE.md) gives a business walkthrough, and the [architecture document](PROJECT_ARCHITECTURE.md) gives the full system design. This guide is the starting point for future modifications.

Production use would require business-approved source/currency definitions, proper user identity and roles, durable approvals and audit records, distributed idempotency, a posting/reconciliation policy, and a governed supplier-communications process. Those are future design tasks, not current POC features.
