# Procurement chat

For the full business and technical explanation, see [Procurement AI: complete project guide](PROJECT_GUIDE.md).

Run `.\.venv\Scripts\python.exe chat.py` and open http://127.0.0.1:8941.
The header shows the active mode. With an empty `GROQ_API_KEY`, chat uses keyword rules.

To enable AI, set `GROQ_API_KEY` in the local ignored `.env` using
[Groq Console](https://console.groq.com/keys), then restart chat.
The default `GROQ_MODEL` is `openai/gpt-oss-120b`. Check [free plan limits](https://console.groq.com/docs/rate-limits).
Enable this only if you can share questions, the previous document ID and displayed
record data (including supplier names and amounts) with Groq.

Try “Investigate an overcharged ERPNext invoice” or “Find single-invoice Databricks matches”.
The light chat workspace has a searchable conversation sidebar, a mobile drawer,
and a fixed composer. It saves conversations and displayed records locally in `instance/history.sqlite3`
in plain text. Use the same browser profile and address to resume a chat. Clearing
the browser cookie loses access without deleting the file. Delete chats from the
sidebar. Anyone with access to this profile or file can read saved business data.
Approvals, email previews and audio are excluded from the archive. Session totals
and pending approvals are temporary. Use a fresh review for financial actions.
Up to eight recent exchanges with truncated evidence can be sent to Groq.
The usage panel shows the latest chat rate-limit headers since server startup.

The warehouse search compares the CF25 AP view with the purchase report. The
invoice rate is derived from the AP total for a single matched line. Currency is
available from ERPNext. A CF25 draft needs an exact linked PO, matching supplier,
article, supplier invoice number, quantity and rates, with no prior adjustment.
Local demo POs use ERPNext alone.

On a fresh local Frappe Docker demo, run `.\.venv\Scripts\python.exe -m app.erpnext.fields`
once to install the 13 read-only fields on Purchase Invoice. The Databricks overbilling
section appears for returns with a source PO number. Source values without a JOD
label retain the original amounts because the report omits the currency code.
For the local business demo, set `ERPNEXT_LOCAL_POC=1` and restart chat. Choose
**Overbilling cases**, **Review POC draft**, then **Approve draft**. These
buttons bypass Groq. For an external PO without a linked posted invoice this
creates a standalone return draft using the net JOD recovery, one negative
adjustment line, M1001 and an illustrative 130 INR/JOD rate. The app matches
Databricks `supplier_name` to one enabled ERPNext supplier. If missing, the
approval also creates a local Company supplier. This needs Supplier read and
create permissions. Use the local JOD payable account `POC Creditors JOD - CTeBS`
for these standalone returns. A supplier created before a draft failure is reused on retry.
The supplier invoice reference is `POC-<po_number>`. Never submit these
demo drafts. The existing invoice-linked workflow remains available.
The top PO list is cached for up to 30 seconds to make repeated browsing faster.
Draft approval always rechecks Databricks and ERPNext live before any write.

For Outlook supplier tests on Windows, configure `SUPPLIER_MAIL_PROVIDER=outlook`,
`INTERNAL_TEST_DOMAIN` and `SUPPLIER_TEST_EMAIL` in the ignored `.env` file.
Extract the signed Microsoft.Graph.Authentication 2.42.0 PowerShell Gallery
package into `instance/graph-2.42.0` and restart the chat. Use **Debit notes**
to review a standalone POC draft and its email preview. Sending requires a
separate click, delegated Microsoft Mail.Send consent and a signed-in account
matching the configured recipient. The app does not store a Microsoft password.
Microsoft Graph securely caches the signed-in session for the current Windows
user so a new browser sign-in is not needed for every approved email.
Check Sent Items and the inbox before retrying an unconfirmed send.
The supplier preview includes a PDF summary built from the verified unposted
ERPNext draft and its 13 Databricks fields. The separate **View PDF attachment**
button lets the user inspect it before approving the email. The PDF is labelled
as a POC draft, since the local ERPNext print renderer may be unavailable.
After reviewing an unposted POC draft, you can type **send a mail**, **send email**,
or **email the supplier**. Chat prepares the same internal test preview. Check the
recipient and PDF, then click **Send internal test email**. Typing the request
does not send the message. If no draft is selected, chat lists debit notes for
selection. Only the configured internal test address can receive this demo email.

For SMTP email tests, set the SMTP and internal test settings in `.env.example`
in your local `.env`. Use only approved internal mailboxes in the configured domain.
Draft approval includes the displayed Finance notification. The supplier simulation
requires a separate click after preview. SMTP acceptance does not confirm delivery.

Start ERPNext before reviewing invoices. Draft proposals require matching submitted
single-line records with an untaxed, undiscounted price overcharge. An existing
draft or submitted return blocks a second draft. Approval rechecks the records,
creates an unposted return and reads it back. The model cannot approve or submit.
