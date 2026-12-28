# LedgerMind — Agentic Financial Recovery & Reconciliation

## LedgerMind dashboard POC

### Standalone Databricks recovery configuration

Current local POC configuration uses `LEDGERMIND_POC_TEMPLATE=ACC-PINV-2026-00009` (the correct spelling is **LEDGERMIND**). This non-secret setting was added to the local `.env`; credentials and the disabled automatic-processing flag were untouched. The existing template resolver supplies:

| Configuration | Value read from the POC template |
| --- | --- |
| `LEDGERMIND_COMPANY` | `Classic Technologies` |
| `LEDGERMIND_PAYABLE_ACCOUNT` | `POC Creditors JOD - CTeBS` |
| `LEDGERMIND_ADJUSTMENT_ACCOUNT` | `Stock Received But Not Billed - CTeBS` |
| `LEDGERMIND_RECOVERY_ITEM` | `M1001` |
| `LEDGERMIND_COST_CENTER` | `Main - CTeBS` |
| `LEDGERMIND_TAX_POLICY` | `no_tax` (the template has no tax rows) |

These are the existing POC values, not a proposed new accounting model. With template mode active, the six explicit environment settings may remain blank; the resolver reads the document and its item. The recovery line amount remains exactly `net_potential_recovery_JOD`, without multiplying by 130. The saved template conversion field still affects ERPNext's base-currency accounting metadata; no submission or accounting-currency validation was performed in this configuration-only task. Ready means the existing evidence and POC preflight passed, not that submission has been tested. Process All remains disabled.

**Local POC template mode:** set `ERPNEXT_LOCAL_POC=1` and `LEDGERMIND_POC_TEMPLATE=ACC-PINV-2026-00009` to reuse the saved standalone return's company, payable account, service item, expense account, cost center, UOM and ERPNext conversion metadata. This mode reads the reference document instead of requiring Company master Read permission. It is restricted to localhost. The Databricks `net_potential_recovery_JOD` is copied directly to the negative service line: it is never multiplied by the template conversion rate. ERPNext still uses its conversion metadata for company-base ledger amounts and enforces its own accounting validations. An exact missing supplier can be created during authorized processing, as in the existing POC; scanning never creates suppliers. The reference must remain a one-line untaxed JOD standalone return with stock updates disabled. The stricter explicit-account configuration below remains available when template mode is unset.

Template mode does not override `_CASES` or `DETAIL_SQL` evidence validation. In the controlled read-only preflight for the requested single live run, `invoice_details(document="", limit=20)` returned zero qualifying records. Consequently no financial document was created/submitted and no email sent. The POC has not passed a real end-to-end run. Leave `LEDGERMIND_AUTO_PROCESS=0` until a source case passes detail validation and the single-case test completes; do not run the other 20 cases first.

Read-only inspection of the current site: the integration user can list one company name but Company document GET returns HTTP 403; its currency and defaults therefore remain **unverified**. The accessible inventory contains one JOD Payable account, zero JOD Expense/Income adjustment accounts, one cost center, and zero enabled non-stock items. Accounting Dimension reads were unavailable. These observations are limited to what this API user can see; they do not prove that hidden records do not exist. Exact visible names are saved locally in Git-ignored `instance/recovery-accounting-inventory.json`. Re-run `.\.venv\Scripts\python.exe -m app.erpnext.inspect_recovery` for a read-only inventory.

Manual setup required before processing:

| Setting | Required ERPNext configuration | App configuration |
| --- | --- | --- |
| Company | Grant Company Read and confirm base currency JOD. If the current company has another currency, finance must provide an appropriate JOD company or approve a separate FX implementation; do not change an existing company's currency merely to pass this check. | `LEDGERMIND_COMPANY`: exact document name |
| Payable | Enabled non-group account, same company, JOD, account type Payable. Review the visible JOD payable account; its presence alone does not approve it for recovery posting. | `LEDGERMIND_PAYABLE_ACCOUNT` |
| Adjustment | Finance-approved enabled non-group JOD Expense or Income account in the same company. A negative service line credits this account while debiting supplier payable; finance must approve that treatment for external recoveries. | `LEDGERMIND_ADJUSTMENT_ACCOUNT` |
| Recovery service | Create or expose an enabled Item with Maintain Stock off, purchase use enabled, a valid stock UOM, and no item tax template for this no-tax path. | `LEDGERMIND_RECOVERY_ITEM` |
| Cost center | Enabled non-group cost center belonging to the selected company. Required explicitly by this builder. | `LEDGERMIND_COST_CENTER` |
| Tax | Finance must confirm no tax for the recovery. The builder rejects other policies and item tax templates rather than guessing a tax reversal. | `LEDGERMIND_TAX_POLICY=no_tax` only after confirmation |
| Supplier | Exact unique enabled match to Databricks supplier name; default currency empty or JOD. Configure any company-specific party account consistently with the selected JOD payable. | Resolved automatically; no supplier ID accepted from browser |

No FX lookup or rate configuration is needed when company, transaction and payable currency are JOD: `conversion_rate=1` is the currency identity, and the adjustment amount is the verified Databricks `net_potential_recovery_JOD`. The builder queries and validates Company, Account, Item/UOM, Cost Center and Supplier records automatically. It never automatically chooses which company or recovery account finance intends; the six settings above are explicit `.env` choices. Existing `.env` credentials and processing flags were not changed.

Minimum permissions: integration-user **Read** on Company, Account, Item (including its tax/default child fields), UOM, Cost Center and Supplier; **Read/List, Create, Write, Submit and Print** on Purchase Invoice and access to its item/tax child fields. Scope user permissions to the selected company and relevant records. Printing may also need access to the site's selected Print Format and Letter Head. Grant Read on Accounting Dimension and relevant dimension records so finance can check company-specific mandatory dimensions; custom mandatory fields, naming series, fiscal year, posting dates and workflows still apply. This builder supplies the standard cost center only; additional mandatory dimensions/custom fields need explicit implementation before processing. Do not grant Administrator, Ignore Permissions, Cancel, Delete, company/account/item creation, or Supplier creation for this workflow. These are requested minimum capabilities, not a claim that the current user already has them. ERPNext must still perform all create and submit validations.

Process/Process All remain disabled. A successful configuration check is necessary but does not prove that a real submission has succeeded; no live accounting transaction was attempted.

The new dashboard reconciliation uses Databricks evidence and a standalone ERPNext Purchase Invoice return. It does not require or compare against an original ERPNext invoice. The original draft and linked-invoice functions remain for the legacy chatbot.

Before enabling Process, finance must configure a real JOD Company, a non-group JOD Payable account for that company, an approved Expense or Income adjustment account in JOD, an enabled non-stock recovery service Item, and a company Cost Center. Set their exact ERPNext names in `LEDGERMIND_COMPANY`, `LEDGERMIND_PAYABLE_ACCOUNT`, `LEDGERMIND_ADJUSTMENT_ACCOUNT`, `LEDGERMIND_RECOVERY_ITEM`, and `LEDGERMIND_COST_CENTER`. Set `LEDGERMIND_TAX_POLICY=no_tax` only if finance confirms these recovery adjustments have no tax. Taxed adjustments and non-JOD company conversion require a defined accounting policy and are currently rejected. Each Databricks supplier must already exist uniquely and be enabled in ERPNext. The integration user requires read/create/submit/print permissions for these returns and access to the configured company and dimensions.

`app/erpnext/standalone.py` reads and validates these ERPNext records, creates a negative recovery service line for the Databricks net JOD amount, and preserves evidence in remarks under the stable `LM-RECOVERY-<PO>` reference. It does not use the legacy demo accounts, item, company or exchange rate. The existing shared run service verifies the draft, submits it, verifies submission, retrieves ERPNext's PDF and sends the internal test notice. Process remains dependent on valid Databricks detail evidence and configured accounting records. Automated submission is disabled by default; its new standalone path is tested with mocks, not a live posting.

LedgerMind is the application name. Its dashboard is the main page at **http://127.0.0.1:8941/**. The previous procurement chat remains available at `/legacy-chat`.

1. Install dependencies from `requirements.txt` in the existing virtual environment.
2. Configure Databricks and ERPNext in the Git-ignored `.env` file as described below. LedgerMind itself needs no API key or access token.
3. Run `.\.venv\Scripts\python.exe chat.py` and open the main page. It starts a read-only scan automatically; **Scan Now** repeats it.
4. Review case evidence. When a case is Ready and the local POC processing flag is enabled, **Process**, **Process Selected**, and **Process All** run the same backend service. A Process click authorizes draft creation, submission, ERPNext PDF retrieval, and one internal test email for the exact selected cases and displayed amounts. No intermediate approval is required on this dashboard.

The dashboard has no built-in synthetic records or simulated financial actions. Without live source connections, scanning reports an error and creates no cases. The journal is `instance/ledgermind.sqlite3` and contains sensitive investigation and run history in local plain-text SQLite; restrict filesystem access and back it up according to your finance policy. The POC is intended for a single local operator on `127.0.0.1`, not public hosting. The backend binds a Process request to the browser session, CSRF token, exact cases, amounts, and case versions, and revalidates source evidence before each financial action.

Automated Process requires `LEDGERMIND_AUTO_PROCESS=1`, an ERPNext URL on localhost, and the existing authorized internal test mailbox. It is off by default. The legacy standalone CF25 draft route uses a demo item and illustrative conversion and **cannot be submitted** by the new Process service. The new service accepts verified standalone Databricks recoveries with explicit ERPNext accounting configuration; a unique purchase-report evidence match is still required. The homepage discovers the top 20 current warehouse candidates whose invoice value exceeds PO value on both source and JOD bases, then reconciles them in the background. **Process All** means Ready cases matching the current search and status filter; the table header selects only its current page. The AP view currently reports zero GRN quantity for CF25 rows, so receipt quantity must be verified in the purchase report before a case becomes eligible.

External Groq chat and transcription transport is disabled for confidential workflows, even when an old `GROQ_API_KEY` is present. The LedgerMind assistant calculates common answers deterministically from local case and run data. It can optionally use a loopback Ollama model to classify unusual question wording; only the question is sent to that local model, never the case dataset, and the answer is still calculated by Python. The existing chat remains for deterministic and read-only queries. See [the architecture](docs/PROJECT_ARCHITECTURE.md) for security and state boundaries.

The dashboard follows `ui-reference/` and serves IBM Plex Sans from `static/ledger/fonts/` under the included Open Font License. It does not request Google Fonts from the browser. The floating assistant opens from the bottom-right corner with a welcome message and answers supported questions from persisted investigations.

For the complete business and technical explanation, see the [Procurement AI: Complete Project Guide](PROJECT_GUIDE.md).

For the current implementation architecture, see the [detailed Markdown document](docs/PROJECT_ARCHITECTURE.md). The [PDF edition](docs/PROJECT_ARCHITECTURE.pdf) documents the earlier chatbot design.

To change SQL queries, business rules, routing, or integration settings, use the [POC change guide](docs/CHANGE_GUIDE.md).

## 1. Getting Started

Run the following command from the project root:

```powershell
.\.venv\Scripts\python.exe chat.py
```

Open the application in your browser:

**http://127.0.0.1:8941**

The main page is the LedgerMind dashboard. The previous chat at `/legacy-chat` uses deterministic rules for supported business queries; its status reports that external model transport is disabled.

## 2. Local AI and automated POC mode

Groq chat completion and audio transcription are disabled for confidential workflows. Adding `GROQ_API_KEY` does not enable network transport. The LedgerMind assistant answers from local investigated cases using deterministic code. For optional local LLM intent routing, set `LEDGERMIND_LOCAL_LLM_URL=http://127.0.0.1:11434/api/generate` and `LEDGERMIND_LOCAL_LLM_MODEL` to an installed Ollama model. The assistant never asks the model to calculate financial values. Older model integration tests use mocked transport; they do not send real data.
Browser voice input is also disabled by default in the live chat because browser speech recognition can use an external service.

To enable the end-to-end Process action in a vetted local POC, set `LEDGERMIND_AUTO_PROCESS=1` in `.env`, keep ERPNext on localhost, and configure `INTERNAL_TEST_DOMAIN` and `SUPPLIER_TEST_EMAIL` to the internal test mailbox. Restart the server. This enables real ERPNext submission and a real test email when a user clicks Process; leave it at `0` until accounting mappings, API permissions, PDF print, and mailbox delivery have been manually verified. The legacy workflow notes below predate LedgerMind; its separate draft and email approvals still apply to `/legacy-chat`.

Run synthetic automated tests with `.\.venv\Scripts\python.exe -m unittest discover -s tests -q` and `node --test tests/voice.test.cjs`. If a local Ollama model is configured, run `.\.venv\Scripts\python.exe -m tests.eval_local_intents` for the optional six-question synthetic LLM intent evaluation. That evaluation does not access financial records.

### Local ERPNext setup and manual verification

The local container was inspected with `docker exec frappe_docker-backend-1 bench version`: ERPNext 16.64.0 and Frappe 16.67.0. The new submit call uses Frappe's `frappe.client.submit` method and verifies the returned document with a fresh read. The integration user needs read access to the source Purchase Invoice, linked Purchase Order and Purchase Receipt, Supplier, Company, Account and Item; create, read, print and submit permission for Purchase Invoice returns; and access to the applicable company and accounting dimensions. It does not need Administrator or broad Supplier creation rights for the linked path. Confirm the correct JOD payable account, expense account, cost center, taxes, and `update_stock=0` on a deliberately prepared linked test case before enabling automated posting. Outlook delivery uses the existing test-mail configuration and the internal mailbox only.

1. Start with `LEDGERMIND_AUTO_PROCESS=0`, open the dashboard, and click **Scan Now**. Inspect the status and reason for each candidate. The currently diagnosed top 20 are blocked by purchase-report ambiguity or missing unit-rate evidence; they cannot be processed as posted accounting adjustments.
2. Prepare an intentionally valid single-line ERPNext POC invoice with a submitted PO and receipt, matching the Databricks PO, supplier, invoice, article, quantity, currency, and recovery amount. Verify that its debit-note accounting fields and ERPNext print format are correct. A standalone demo return is insufficient.
3. Set `LEDGERMIND_AUTO_PROCESS=1` only in the local `.env`, restart `chat.py`, then verify the dashboard shows the prepared case as **Ready**. Click **Process** once. This click authorizes one real submission and one real test email.
4. Watch the persisted stages and confirm in ERPNext that the debit note is a return with `docstatus=1`, no stock movement, correct supplier, source invoice, company, accounts, and negative JOD total. Open its submitted PDF from the case detail. Confirm the message went only to `SUPPLIER_TEST_EMAIL`; provider acceptance does not prove inbox delivery.
5. If a stage is Failed, use **Retry** only when offered. If it is **Unconfirmed**, reconcile ERPNext and Outlook Sent Items manually before any action. Do not click Process again or recreate the note. Turn `LEDGERMIND_AUTO_PROCESS` back to `0` when the controlled POC is complete.

No real ERPNext submission or email delivery was performed by the automated tests. The currently blocked live candidates do not establish a working end-to-end integration until a valid linked test case passes the manual steps above.

## 3. Example Queries

Try the following queries to explore the application:

- `Investigate an overcharged ERPNext invoice`
- `Find single-invoice Databricks matches`

The light-themed chat workspace includes:

- Searchable conversation sidebar.
- Mobile navigation drawer.
- Fixed message composer.
- Conversation history.
- Displayed business record information.

## 4. Conversation History and Data Storage

Conversations and displayed records are saved locally in:

```text
instance/history.sqlite3
```

The data is stored in plain text.

Important considerations:

- Use the same browser profile and application address to resume a conversation.
- Clearing the browser cookie removes access to the existing conversation but does not delete the history file.
- Conversations can be deleted from the sidebar.
- Anyone with access to the browser profile or history file can read the saved business data.
- Approvals, email previews, and audio are excluded from the conversation archive.
- Session totals and pending approvals are temporary.
- Use a fresh review before performing financial actions.

Conversation exchanges are not sent to Groq in the current confidential mode.

Provider quota information remains available through the server mode endpoint for operators; the business UI does not show it.

## 5. Databricks and ERPNext Integration

### 5.1 Warehouse Search

The warehouse search compares the CF25 AP view with the purchase report.

- The invoice rate is derived from the AP total for a single matched line.
- Currency information is obtained from ERPNext.

A CF25 debit note draft requires:

- An exact linked purchase order (PO).
- Matching supplier.
- Matching article.
- Matching supplier invoice number.
- Matching quantity and rates.
- No previous adjustment against the invoice.

Local demo purchase orders use ERPNext alone.

### 5.2 ERPNext Custom Fields

On a fresh local Frappe Docker demo, run the following command once:

```powershell
.\.venv\Scripts\python.exe -m app.erpnext.fields
```

This installs 13 read-only custom fields on the ERPNext Purchase Invoice DocType.

The Databricks overbilling section appears for returns that have a source PO number.

> **Currency note:** Source values without a JOD label retain their original amounts because the report does not provide a currency code.

## 6. Local ERPNext POC Mode

To enable the local business demo, configure the following in your local `.env` file:

```env
ERPNEXT_LOCAL_POC=1
```

Restart the chat application after changing the configuration.

### 6.1 POC Workflow

Use the following buttons in the chat interface:

1. **Overbilling cases**
2. **Review POC draft**
3. **Approve draft**

These buttons bypass Groq.

### 6.2 Standalone Return Draft Creation

For an external PO without a linked posted invoice, the application creates a standalone return draft using:

- Net JOD recovery amount.
- One negative adjustment line.
- Item code: `M1001`.
- Illustrative exchange rate: `130 INR/JOD`.

The application matches the Databricks `supplier_name` against an enabled ERPNext supplier.

If the supplier does not exist:

- The approval process creates a local Company supplier.
- This requires Supplier read and create permissions.
- A supplier created before a draft creation failure is reused during retry.

Use the following local JOD payable account for standalone returns:

```text
POC Creditors JOD - CTeBS
```

The supplier invoice reference follows this format:

```text
POC-<po_number>
```

> **Important:** Never submit these demo drafts. They must remain unposted.

The existing invoice-linked workflow remains available.

### 6.3 Performance and Validation

- The top PO list is cached for up to 30 seconds to improve repeated browsing.
- Draft approval always rechecks Databricks and ERPNext live before performing any write operation.

## 7. Outlook Supplier Email Testing

Outlook supplier email testing is supported on Windows.

### 7.1 Configuration

Configure the following variables in your local, Git-ignored `.env` file:

```env
SUPPLIER_MAIL_PROVIDER=outlook
INTERNAL_TEST_DOMAIN=your_internal_domain
SUPPLIER_TEST_EMAIL=your_internal_test_email
```

### 7.2 Microsoft Graph Authentication Setup

1. Obtain the signed `Microsoft.Graph.Authentication` version `2.42.0` PowerShell Gallery package.
2. Extract it into:

   ```text
   instance/graph-2.42.0
   ```

3. Restart the chat application.

### 7.3 Email Approval Workflow

1. Open the **Debit notes** section.
2. Review a standalone POC draft.
3. Review the generated email preview.
4. Inspect the PDF attachment using **View PDF attachment**.
5. Click **Send internal test email** to send the message.

Sending requires:

- Separate user approval through the send button.
- Delegated Microsoft `Mail.Send` consent.
- A signed-in Microsoft account matching the configured recipient.

The application does not store a Microsoft password.

Microsoft Graph securely caches the signed-in session for the current Windows user, so a new browser sign-in is not required for every approved email.

> **Important:** Check Sent Items and the recipient's inbox before retrying an unconfirmed send.

### 7.4 Supplier Email Preview and PDF

The supplier email preview includes a PDF summary generated from:

- The verified, unposted ERPNext draft.
- Its 13 Databricks fields.

The **View PDF attachment** button allows the user to inspect the document before approving the email.

The PDF is labelled as a POC draft because the local ERPNext print renderer may be unavailable.

### 7.5 Email Requests Through Chat

After reviewing an unposted POC draft, you can type any of the following requests:

- `send a mail`
- `send email`
- `email the supplier`

Chat prepares the same internal test email preview.

Before sending:

1. Verify the recipient.
2. Review the email content.
3. Inspect the PDF attachment.
4. Click **Send internal test email**.

Typing an email request does not send the message.

If no draft is selected, the chat application lists debit notes for selection.

> **Restriction:** Only the configured internal test email address can receive emails through this demo workflow.

## 8. SMTP Email Testing

SMTP email testing is also supported.

Configure the SMTP and internal test settings in your local `.env` file using the values documented in `.env.example`.

Use only approved internal mailboxes within the configured domain.

Important points:

- LedgerMind draft approval does not automatically send a Finance notification.
- The supplier email simulation requires a separate user click after reviewing the preview.
- SMTP acceptance does not guarantee successful email delivery.

## 9. Financial Validation and Approval Controls

Start ERPNext before reviewing invoices.

The application applies the following validation requirements before proposing a debit note:

1. Matching submitted ERPNext records.
2. Single-line invoice records.
3. An untaxed and undiscounted price overcharge.
4. No existing draft or submitted return against the invoice.

An existing draft or submitted return blocks the creation of a second draft.

When the user approves a draft, the application:

1. Rechecks the relevant Databricks and ERPNext records.
2. Creates an unposted return document.
3. Reads the created document back for verification.

**The AI model cannot approve or submit financial documents.**

Human approval is required before the application creates a draft, and the resulting document remains unposted.
