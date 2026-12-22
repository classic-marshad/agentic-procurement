# Procurement Chat

For the complete business and technical explanation, see the [Procurement AI: Complete Project Guide](PROJECT_GUIDE.md).

For the end-to-end implementation architecture, see the [detailed Markdown document](docs/PROJECT_ARCHITECTURE.md) or the [PDF edition](docs/PROJECT_ARCHITECTURE.pdf).

To change SQL queries, business rules, routing, or integration settings, use the [POC change guide](docs/CHANGE_GUIDE.md).

## 1. Getting Started

Run the following command from the project root:

```powershell
.\.venv\Scripts\python.exe chat.py
```

Open the application in your browser:

**http://127.0.0.1:8941**

The application header displays the active AI mode.

- If `GROQ_API_KEY` is empty, the application uses keyword-based rules.
- If `GROQ_API_KEY` is configured, the application can use Groq-powered AI.

## 2. Enabling AI Mode

To enable AI functionality:

1. Open the local `.env` file.
2. Add your Groq API key:

   ```env
   GROQ_API_KEY=your_groq_api_key
   ```

3. Obtain an API key from the [Groq Console](https://console.groq.com/keys).
4. Restart the chat application.

The default primary and fallback models both support Groq tool calling:

```env
GROQ_MODEL=openai/gpt-oss-120b
GROQ_FALLBACK_MODEL=openai/gpt-oss-20b
```

The agent uses the same `GROQ_API_KEY` for both. A 429 response with a `Retry-After`
of up to two seconds is retried once for that model request. Longer waits switch to
the fallback. If both models are limited, the chat stops and displays the earliest
known retry time. Completed Databricks and ERPNext tool actions are never retried by
this model fallback. The server logs only the model, HTTP status, and rate-limit
headers; it does not log prompts, records, or API keys.

Check the [Groq free plan limits](https://console.groq.com/docs/rate-limits).

> **Privacy consideration:** Enable Groq integration only if you are comfortable sharing user questions, previous document IDs, and displayed record data (including supplier names and amounts) with Groq.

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

Up to eight recent conversation exchanges, including truncated evidence, can be sent to Groq.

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

- Draft approval includes the displayed Finance notification.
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
