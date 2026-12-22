# Procurement AI: complete project guide

This guide describes the application **as implemented in this repository**. It is written for a business reviewer who wants to understand the demonstration and for a developer who needs to maintain it. The current application is a local procurement proof of concept (POC), with a browser chat, a Python backend, Databricks analytics, ERPNext records, Groq model calls, and optional internal test email.

> **The central distinction:** Databricks identifies a *potential* overbilling recovery. ERPNext holds business documents. A number in a Databricks result does not by itself prove that a supplier agreed, that an ERPNext purchase invoice exists, or that money has been recovered.

## Contents

1. [The idea in one page](#1-the-idea-in-one-page)
2. [What each screen section does](#2-what-each-screen-section-does)
3. [How a question becomes an answer](#3-how-a-question-becomes-an-answer)
4. [Databricks data and all 13 fields](#4-databricks-data-and-all-13-fields)
5. [ERPNext records and cross-system mapping](#5-erpnext-records-and-cross-system-mapping)
6. [The two debit-note workflows](#6-the-two-debit-note-workflows)
7. [Email and PDF workflow](#7-email-and-pdf-workflow)
8. [Voice, chat history, progress, and quotas](#8-voice-chat-history-progress-and-quotas)
9. [Setup and configuration](#9-setup-and-configuration)
10. [Backend endpoints and code map](#10-backend-endpoints-and-code-map)
11. [Example walkthroughs](#11-example-walkthroughs)
12. [Safeguards, limitations, and troubleshooting](#12-safeguards-limitations-and-troubleshooting)
13. [Tests and next steps](#13-tests-and-next-steps)

## 1. The idea in one page

The POC helps a procurement team find purchase orders (POs) whose invoice value exceeds the PO value, review the evidence, and prepare an **unposted** ERPNext debit-note draft. The draft is a proposal for review, not a posted accounting adjustment. A separate, approved internal email test can send a PDF summary of a verified POC draft.

```mermaid
flowchart LR
    U[Business user in chat UI] --> B[Local Flask and LangGraph backend]
    B --> D[(Databricks AP and purchase reports)]
    B --> E[(ERPNext REST API)]
    B --> G[Groq language model and transcription]
    B --> H[(Local SQLite chat history)]
    B --> M[Internal test email via Outlook Graph or SMTP]
    D --> B
    E --> B
    G --> B
    B --> U
```

| Part | Responsibility | What it cannot establish alone |
| --- | --- | --- |
| Databricks | Finds qualifying CF25 overbilling cases, ranks recoveries, and provides PO, GRN, invoice, supplier, and buyer evidence. | Whether an ERPNext document exists, a supplier agrees, or an adjustment was posted. |
| ERPNext | Reads purchase orders, receipts, invoices, suppliers, and returns; stores approved **draft** debit notes. | The full external CF25 PO population when those POs were never imported into ERPNext. |
| Groq | Answers general questions and chooses approved read/review tools when a question needs data. | Authority to approve a draft, post a document, or send an email. It has no web-search tool. |
| Python backend | Validates references, chooses deterministic routes where appropriate, performs tool calls, checks approval tokens, and controls writes. | Business confirmation of contract terms or supplier acceptance. |
| Browser UI | Presents evidence, tables, activity, history, voice input, previews, and approval buttons. | A source of business truth. Displayed results still come from the backend. |

**Terms used throughout this guide:** A **PO** is a purchase order; a **GRN** is a goods receipt note; **AP** is accounts payable; **JOD** is Jordanian dinar. A **debit note** in this implementation is an ERPNext Purchase Invoice return. A **draft** has ERPNext `docstatus = 0`; it has not been submitted or posted. **Potential recovery** is a calculated candidate amount, not money collected or a final accounting balance.

There are **two debit-note paths**:

1. **Invoice-linked path:** An ERPNext submitted purchase invoice links to a submitted PO and receipt. The backend checks a single-line price variance and creates a return draft against that invoice after approval.
2. **Standalone local POC path:** A Databricks `CF25` overbilling case has **no linked ERPNext invoice**. With `ERPNEXT_LOCAL_POC=1`, the backend can create one local, unlinked ERPNext return draft after approval. It records the Databricks fields and uses demo accounting values. This path exists to demonstrate the workflow when external POs are absent from ERPNext.

In both paths, review and approval are separate actions. Neither path automatically submits a document or moves stock.

## 2. What each screen section does

The active UI is in `static/`. `static_backup/` is an older UI copy and is not served by the current backend.

### Left: conversations and settings

- **New chat** starts a fresh chat thread and clears the temporary selection and pending approval for the old thread. Saved older chats remain available in the history list.
- **Search chats** filters locally saved conversation titles. Selecting a chat reopens its displayed questions and answers.
- **Delete chat** removes that thread from the local SQLite archive. It does not delete ERPNext documents.
- **Groq usage** shows the latest model and rate-limit values reported in Groq response headers since this server process started. It is a snapshot, not a guaranteed account balance. Voice transcription has separate limits.
- **Theme** switches the light/dark appearance in browser storage. The conversation sidebar can be collapsed and reopened.

### Center: conversation and actions

- The **top bar** shows the conversation title and whether the model is configured. Its left button toggles chat history; its right button toggles the agent status panel.
- The **welcome cards** send common requests such as top PO cases, debit notes, and invoices.
- **Messages** show the source (for example Databricks or ERPNext), a short answer, evidence tables, links, and an optional activity trace. Long tables scroll horizontally and vertically; headers stay visible while scrolling.
- **Source details** expands the underlying tool text when a model summary is shown. The UI does not show a second copy of a model-generated table when structured source rows are already present.
- A PO row can offer **Review POC draft**, **Check ERPNext**, or **Open ERPNext**, depending on the evidence and whether an existing draft was found. A document row can be selected for more detail.
- The **composer** accepts a typed question. `Enter` sends; `Shift + Enter` inserts a new line. The microphone can dictate editable text. Dictation never authorizes a financial action.
- The **approval bar** appears only when a draft or internal test email is waiting for a decision. A draft and an email each require their own separate approval.

### Right: agent status

The right panel is visible by default on laptop/desktop new chats and after refresh. It shows the animated robot, current status, recent backend activity, connection indicators, and a short safety reminder. The top-right button closes and reopens it. On narrow screens it opens as a slideout with its own close button. The activity text comes from real backend progress stages, not a fabricated list of actions.

## 3. How a question becomes an answer

```mermaid
sequenceDiagram
    participant Browser
    participant Backend as Flask / LangGraph
    participant Model as Groq
    participant Data as Databricks or ERPNext
    Browser->>Backend: POST /chat (question, thread, request ID)
    loop While request runs
        Browser->>Backend: GET /chat/progress/<request ID>
        Backend-->>Browser: Latest recorded stages
    end
    Backend->>Backend: Resolve explicit ID, selected row, source, and intent
    opt General question or tool selection
        Backend->>Model: Question + bounded recent context + tool schemas
        Model-->>Backend: Answer or requested read/review tool
    end
    opt Source lookup
        Backend->>Data: Query verified records
        Data-->>Backend: Rows and document facts
    end
    Backend->>Backend: Validate answer, save safe history, prepare UI response
    Backend-->>Browser: Answer, rows, source, links, optional approval preview
```

The browser sends a thread UUID and request UUID with each question. The backend maintains a temporary selected record, visible row IDs, recent exchanges, and any pending approval for that thread. When `GROQ_API_KEY` is configured, Groq interprets each question and chooses an approved tool or answers directly. The backend executes tool calls, verifies records, and controls all draft and email actions. Without a Groq key, keyword rules provide limited fallback behavior.

The LangGraph state machine is deliberately small: `route` interprets the request; `resolve_po` runs only when a draft request names a PO that must be linked to an invoice or evaluated as a local POC; and `approval` runs only after a verified case has been prepared. `approval` pauses the graph with a preview. A later button click resumes that same temporary graph with an approve/reject decision. An unrelated new request removes the old pending decision, so it cannot accidentally approve a different case.

The model can answer ordinary writing or explanation questions directly. For live procurement facts it receives **tool descriptions**, requests a tool call, and receives the backend's returned evidence. The backend limits a model turn to four tool calls, rejects repeated identical queries, validates tool arguments, and checks that a document ID requested by the model appeared in user or tool evidence. It also checks generated ERPNext-style IDs and JOD/INR amounts against available evidence. These checks reduce false claims; they do not make every natural-language statement infallible.

When context or evidence is insufficient, the response should say what is unknown and ask for the missing reference. A missing search result is not treated as proof that a document never existed. The user can choose a visible row by ID or position, such as “the second one”; ambiguous references trigger a clarification.

### Source and count rules

| Request example | Route and expected result |
| --- | --- |
| “Show top PO cases” | Databricks CF25 overbilling list, filtered by exact ERPNext presence checks; only POs absent from ERPNext appear. |
| “Give me 3 POs” | Up to three qualifying Databricks POs absent from ERPNext. |
| “Show 3 ERPNext POs” | Recent ERPNext purchase orders, with a requested limit of three. If fewer are returned, the answer says how many this list showed. |
| “List invoices” | Databricks invoice references for CF25 POs absent from ERPNext. |
| “Show 3 invoices from Databricks” | Up to three qualifying AP/purchase-report detail matches. |
| “Show debit notes” | Requests an explicit ERPNext source because debit-note documents live there. |
| “Show corresponding data for CF25/PO…” | Databricks detail for the PO, with an exact ERPNext presence check. Ask for ERPNext explicitly to read ERPNext document details. |
| A general question | Groq answer when configured, without an unnecessary procurement lookup. |

With Groq configured, the model selects the source tool for every question. The server enforces an explicit list size of 1–50 and checks exact document references; the user should still verify that the displayed source matches the request. Without Groq, keyword rules provide limited fallback behavior.

## 4. Databricks data and all 13 fields

The SQL in `app/databricks/queries.py` reads `dbw_lakehouse_we_uat.platinum.vw_rpt_ap` and, for invoice detail, `dbw_lakehouse_we_uat.platinum.vw_rpt_purchase_report`. The core candidate query selects `CF25%` POs with positive quantity and source PO value, equal PO/GRN/invoice quantities, and positive net JOD recovery. Gross JOD overbilling is `COALESCE(paid_value_JOD, 0) + COALESCE(AP_Value_JOD, 0)`; `AP_Value_JOD` is negative. Net recovery subtracts `COALESCE(AdjustedDN_JOD, 0)`. It supports an exact PO filter and a supplier-name substring filter. Results are ranked by net JOD potential recovery.

For questions that need a different filter, grouping, calculation, or PO detail, Groq can propose a SELECT over those two views. `app/databricks/analytics.py` parses and validates it, blocks writes, other sources, and non-allowlisted functions, and caps the result at 50 rows. This read-only result is evidence for an answer; it does not establish debit-note eligibility. Draft review always uses the separate fixed candidate checks and live ERPNext verification.

The table displays 18 columns, including the 13 business fields stored in `app/erpnext/fields.py` and five additional JOD source measures. The screen places net recovery near the front for scanning; the ERPNext custom fields keep the source order below.

| # | Databricks column | Meaning in this POC |
| --- | --- | --- |
| 1 | `po_number` | Source CF25 purchase-order identifier. |
| 2 | `supplier_name` | Supplier name from the AP report; used for exact supplier checks and local supplier creation after approval. |
| 3 | `buyer_name` | Buyer reported for the PO. |
| 4 | `po_total_qty` | Total ordered quantity used in the qualifying comparison. |
| 5 | `po_total_value` | Total PO value in the report's source amount basis. |
| 6 | `grn_qty` | Goods receipt quantity. |
| 7 | `invoice_value` | Total billed value in the report's source amount basis. |
| 8 | `invoice_quantity` | Billed quantity. |
| 9 | `overbilled_value` | `invoice_value - po_total_value`, in the report's source amount basis. |
| 10 | `overbilling_pct` | `(overbilled_JOD / po_total_value_JOD) × 100`; the denominator must be positive. |
| 11 | `overbilled_JOD` | `COALESCE(paid_value_JOD, 0) + COALESCE(AP_Value_JOD, 0)`. |
| 12 | `debit_note_already_raised_JOD` | Prior adjustment amount from `AdjustedDN_JOD`, rounded to JOD. |
| 13 | `net_potential_recovery_JOD` | `overbilled_JOD - debit_note_already_raised_JOD`; the amount proposed for recovery in the standalone POC. |

**Currency matters.** The source report does not expose a currency code for every non-JOD amount. The UI labels the JOD fields explicitly and marks source-basis amounts as such. The `130 INR/JOD` figure used in the local ERPNext standalone draft is an **illustrative demo conversion**, not a verified market exchange rate. Do not use it to value a real posting.

The invoice-detail query adds invoice number, GRN number, article code, PO unit value, and a **derived invoice rate**. That rate is only calculated when the purchase report has one line for the PO and supplier, quantities, values, invoice number, and GRN agree. If those checks fail, the rate is absent and the match is described as ambiguous. Supplier ranking groups qualifying rows by supplier and reports distinct PO count and summed potential recovery; it is a ranking, not a settlement ledger.

The backend can cache an unfiltered first-page case query for **30 seconds** by requested limit. This helps repeated browsing, while draft approval still requests a fresh exact PO snapshot and rechecks ERPNext. Databricks connection and network delays can still make an uncached query slower than a local UI interaction.

## 5. ERPNext records and cross-system mapping

ERPNext is accessed through its REST resource API using the configured API key and secret. The app reads `Purchase Order`, `Purchase Receipt`, `Purchase Invoice`, and `Supplier`. An ERPNext debit note is represented here as a **Purchase Invoice return** (`is_return = 1`). Lists exclude cancelled records. Remote ERPNext base URLs must use HTTPS; the standalone POC write path is limited to an ERPNext host on the local machine.

| Identifier shape | System and use |
| --- | --- |
| `CF25/PO...` | Source Databricks purchase order; it may be absent from ERPNext. |
| `PUR-ORD-...` | ERPNext purchase order. |
| `MAT-PRE-...` | ERPNext purchase receipt. |
| `ACC-PINV-...` | ERPNext purchase invoice or return/debit-note draft. The `is_return` and `docstatus` fields determine which. |
| `POC-CF25/PO...` | Supplier-invoice reference (`bill_no`) assigned to a standalone local POC return to retain the source PO identifier. |

ERPNext document IDs and CF25 Databricks PO IDs are different namespaces. A Databricks CF25 PO might not exist in ERPNext at all. The app therefore does not join records just because a supplier name or amount looks similar. A cross-system match needs an exact PO reference from a linked invoice line, an ERPNext custom Databricks PO field, or the POC supplier-invoice reference `POC-<po_number>`. It then requires one current matching Databricks row and matching supplier names. If several ERPNext records reference the PO, the user must choose one. If a POC draft amount differs from current Databricks recovery, the answer marks that mismatch for review.

The local POC can install **13 read-only custom fields** on ERPNext Purchase Invoice under a “Databricks overbilling” section. The field names use the prefix `custom_dbx_`. A POC draft copies all 13 source values into those fields; a later readback checks that they match. The custom section is shown for returns with a Databricks PO number. The installation command and its Docker assumptions appear in [Setup](#9-setup-and-configuration).

## 6. The two debit-note workflows

### A. Invoice-linked ERPNext draft

This path begins with a submitted ERPNext purchase invoice or an ERPNext PO that resolves to **one** submitted invoice. The backend checks the invoice, PO, and receipt. The demo rule requires one line on each submitted document; the same supplier, company, currency, item, quantity, unit, and conversion factor; exact PO and receipt links; an untaxed, undiscounted invoice; and a positive invoice rate above the PO rate. Existing draft or submitted adjustments block a second draft.

The amount is calculated server-side:

```text
eligible price difference = billed unit rate - PO unit rate
potential recovery        = invoice quantity × eligible price difference
```

The assistant presents the checked figures and waits for an explicit **Approve draft** or **Reject** decision. The active draft preview also accepts a typed `approve` or `reject`; a voice-dictated transcript cannot authorize it. Approval is bound to a temporary token and expires after ten minutes. On approval the backend rechecks the invoice and adjustments. It creates one unposted Purchase Invoice return against the original invoice, with no stock update and one negative line for the price difference, then reads the new draft back to verify the key fields and negative total. If the write succeeded but verification failed, the user is told to check ERPNext before retrying; blindly retrying could duplicate a record.

An optional **Finance test notification** can be attempted by SMTP after a verified invoice-linked draft if its recipient and SMTP configuration are present. Its status is reported separately from draft creation.

### B. Standalone local CF25 POC draft

This path shows how a business team can review a Databricks case even when its CF25 PO and invoice are **not** ERPNext documents. It requires `ERPNEXT_LOCAL_POC=1` and a local ERPNext host.

```mermaid
flowchart TD
    A[Select a CF25 overbilling case] --> B[Read exact current Databricks row]
    B --> C{One valid row, amounts and quantities consistent?}
    C -- No --> X[Stop and explain blocker]
    C -- Yes --> D{Linked ERPNext invoice or prior POC record?}
    D -- Yes --> X
    D -- No --> E[Show supplier, JOD recovery, setup, and approval preview]
    E --> F{Business user approves?}
    F -- No --> G[No draft created]
    F -- Yes --> H[Recheck Databricks, ERPNext and supplier]
    H --> I[Create supplier locally if missing]
    I --> J[Create unposted ERPNext return draft]
    J --> K[Read back draft and all 13 source fields]
    K --> L[Offer separate internal email preview]
```

Before the preview, the backend checks one exact CF25 case, usable Databricks supplier name, equal positive PO/GRN/invoice quantities, a positive JOD overbilling amount, nonnegative prior adjustment, positive net recovery, and gross minus adjustment matching net within JOD 0.01. It checks that ERPNext has no linked invoice and no existing POC record for the PO. It uses an exact enabled ERPNext supplier if one exists. If absent, the preview clearly says approval will also create a local Company supplier.

On approval the backend repeats the snapshot and duplicate checks. It creates a supplier only if needed, then creates a standalone ERPNext Purchase Invoice return with:

- `docstatus = 0`, `is_return = 1`, `update_stock = 0`, and **no** `return_against` link;
- source reference `bill_no = POC-<CF25 PO>` and all 13 Databricks custom fields;
- the Databricks supplier name, company `Classic Technologies`, JOD payable account `POC Creditors JOD - CTeBS`, and one negative demo item line using `M1001`;
- negative total equal to the **net potential recovery in JOD**;
- illustrative conversion rate `130 INR/JOD` and a “DEMO ONLY — DO NOT SUBMIT” remark.

The backend reads the created record back and verifies its supplier, company, currency, source reference, 13 fields, item, state, and total. This draft is **unlinked** because the source PO and invoice are absent from ERPNext. The item and exchange rate are demonstration placeholders. The draft must not be submitted as a real accounting document. An email is not sent by draft approval.

## 7. Email and PDF workflow

The standalone POC draft can lead to a **separate internal supplier-email simulation**. After selecting an unposted POC draft, a request such as “send a mail” prepares a preview; it does not send. If no draft is selected, chat asks the user to choose one. The backend verifies that the record remains an unposted, no-stock, standalone return with the expected `POC-` reference, matching supplier, JOD currency, and amount. The recipient comes only from the configured `SUPPLIER_TEST_EMAIL` within `INTERNAL_TEST_DOMAIN`; typing an arbitrary address cannot redirect it.

The preview contains a professional subject and message, the internal recipient, and a **POC PDF draft summary**. The PDF includes the ERPNext draft ID, supplier, source PO, proposed recovery, and all 13 Databricks fields. It is generated from the verified ERPNext draft, not a live ERPNext print format. The user can inspect the attachment before clicking **Send internal test email**. That click uses a separate ten-minute email token and rechecks the draft against the preview before sending. Rejecting the preview leaves the draft unchanged.

Two configured delivery implementations exist:

| Provider | How it works | Important condition |
| --- | --- | --- |
| Outlook / Microsoft Graph | A hidden PowerShell helper invokes Microsoft Graph `sendMail` with delegated `Mail.Send` consent and saves to Sent Items. | The signed-in account must match the configured test recipient; the local Graph module must be installed at the documented path. |
| SMTP | Python sends a multipart message, optional HTML body, and PDF attachment over TLS. | SMTP host, sender, optional credentials, and the internal recipient domain must be configured. |

The UI reports that the provider **accepted/submitted** the email; it cannot prove inbox delivery. Check Sent Items and Inbox/Junk before retrying an uncertain send. The configured test mailbox receives the simulation. The POC does not automatically email an actual supplier.

## 8. Voice, chat history, progress, and quotas

### Voice input

The microphone first tries browser audio recording with Groq `whisper-large-v3-turbo` transcription when supported and configured. The recording stops after **five seconds without detected speech**, or immediately when the user presses Stop. The transcript is placed in the editable prompt field; the user still decides when to send. If cloud recording is unavailable, the UI can fall back to browser speech recognition. Microphone permission is required, and voice cannot press approval buttons. The transcription endpoint accepts supported WebM, MP4, or OGG audio up to 16 MB.

### Conversation history and working memory

The browser stores an owner cookie and uses a thread UUID. Completed questions and safe reply data are written to `instance/history.sqlite3` as **plain text** and shown in the left sidebar. The archive omits approval tokens, email approval IDs, and email previews; reopening a past answer cannot reactivate an approval. Deleting a chat deletes local archived turns only. A browser profile/cookie and the local database are needed to reopen its history.

For follow-ups, the running backend also holds temporary thread state: selected document, visible row choices, a bounded recent exchange history, and session draft totals. It retains up to eight recent exchanges for model context, with truncated evidence. Temporary state expires after roughly one hour of inactivity and is lost on server restart. A restarted server can rebuild limited context from saved history, but approvals must be reviewed again. Draft totals refer only to verified drafts created in the current temporary chat session, not all ERPNext drafts.

### Progress and usage

The browser polls `/chat/progress/<request_id>` while a question is running. The backend records real stages such as choosing a route, querying Databricks, checking ERPNext, asking Groq, or generating a PDF. The right panel and inline activity card show recent stages. This explains what is happening during a slow warehouse or model request, although the animation cannot make that external request finish faster.

Groq usage is derived from the latest `x-ratelimit-*` response headers seen by this process. The panel may show no numbers before the first model response, and its values can become stale. It is not a full historical usage report or a guaranteed future quota. Voice transcription has a separate request and limit path.

## 9. Setup and configuration

### Local prerequisites

- Windows/PowerShell for the documented local demo and the Outlook helper;
- Python, a virtual environment, and the packages in `requirements.txt`;
- network access and credentials for the configured Databricks SQL warehouse and ERPNext;
- an ERPNext API account with the required read permissions, and with Supplier/create and Purchase Invoice/create permissions when the POC write path is used;
- a configured Groq key for general model answers and Groq transcription (direct deterministic procurement routes can still run without it).

From the repository root:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
# Fill in .env locally; do not commit credentials.
.\.venv\Scripts\python.exe chat.py
```

Open `http://127.0.0.1:8941/`. The app binds to `127.0.0.1:8941` through Waitress. Start ERPNext before attempting ERPNext reviews or drafts. The `.env` file is ignored and should hold secrets locally.

| Setting | Purpose |
| --- | --- |
| `DATABRICKS_SERVER_HOSTNAME`, `DATABRICKS_HTTP_PATH`, `DATABRICKS_TOKEN` | SQL warehouse endpoint and access token. The SQL currently refers to specific `dbw_lakehouse_we_uat.platinum` views. |
| `ERPNEXT_BASE_URL`, `ERPNEXT_API_KEY`, `ERPNEXT_API_SECRET` | ERPNext REST base and token credentials. A nonlocal URL must use HTTPS. |
| `ERPNEXT_LOCAL_POC=1` | Enables the standalone CF25 draft path, only against a local ERPNext host. |
| `GROQ_API_KEY`, `GROQ_MODEL` | Model access; default model is `openai/gpt-oss-120b` if no model name is supplied. |
| `INTERNAL_TEST_DOMAIN`, `SUPPLIER_TEST_EMAIL` | Restricts supplier-email simulations to one approved internal address in one domain. |
| `SUPPLIER_MAIL_PROVIDER` | `outlook` for Graph, or SMTP behavior otherwise. |
| `FINANCE_TEST_EMAIL`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_FROM`, `SMTP_USER`, `SMTP_PASSWORD` | Optional SMTP notifications and SMTP delivery configuration. Finance notification is used by the invoice-linked path when configured. |

For a fresh local Frappe Docker demo, the repository's installation helper can create the 13 read-only ERPNext Purchase Invoice fields:

```powershell
.\.venv\Scripts\python.exe -m app.erpnext.fields
```

That command assumes Docker container `frappe_docker-backend-1` and site `frontend`; inspect or adapt it for another ERPNext installation. It changes ERPNext metadata, so use it only for the intended local demo environment.

For Outlook tests, the README specifies a local `instance/graph-2.42.0` Microsoft.Graph.Authentication module and delegated `Mail.Send` sign-in. The PowerShell helper is launched without a visible console window and sends only after an approved preview. SMTP can be used instead if correctly configured.

## 10. Backend endpoints and code map

The endpoints below are for the local browser application, not a public multi-user API. Most require the browser session, the local owner cookie, and/or `X-Local-Chat: 1` header.

| Endpoint | Purpose |
| --- | --- |
| `GET /` | Serves the UI and initializes session and owner cookies. |
| `GET /mode` | Returns model configuration and the latest observed Groq quota snapshot. |
| `POST /chat` | Handles questions, new-chat resets, draft approval/rejection, and email approval/rejection. |
| `GET /chat/progress/<request_id>` | Returns recent real activity stages for that request. |
| `POST /transcribe` | Converts supported audio input to editable text through Groq. |
| `GET /history` | Lists locally saved chat threads. |
| `GET /history/<thread>` | Reopens saved turns for one thread. |
| `DELETE /history/<thread>` | Deletes one local archive thread. |
| `GET /email-attachment/<token>?thread=...` | Rebuilds the approved-preview PDF for inspection while the temporary preview is valid. |

| File or folder | Main responsibility |
| --- | --- |
| `chat.py` | Flask app, LangGraph route, progress, thread state, approval interrupts, email actions, and JSON endpoints. |
| `app/agent.py` | Groq chat and transcription calls, tool schemas, argument checks, quota snapshot, uncertainty and grounding checks. |
| `app/databricks/queries.py` | SQL candidate, supplier ranking, and invoice-detail logic. |
| `app/databricks/client.py` | Databricks connector and short first-page cache. |
| `app/erpnext/client.py` | ERPNext REST reads, supplier lookup/create, adjustments, and document links. |
| `app/erpnext/debit_note.py` | Invoice-linked price checks and verified return-draft creation. |
| `app/erpnext/poc.py` | Standalone local CF25 POC snapshot, proposal, duplicate checks, supplier choice, and draft write/readback. |
| `app/erpnext/fields.py` | Names, display labels, installation, and readback checks for the 13 custom fields. |
| `app/mapping.py` | Exact-reference cross-system mapping and follow-up selection. |
| `app/history.py` | SQLite conversation archive with approval capabilities removed. |
| `app/notifications/email.py` | Internal recipient validation, email composition, Outlook/SMTP send, and Finance notification. |
| `app/notifications/attachment.py` | PDF summary generation from a verified POC draft. |
| `app/notifications/send_outlook.ps1` | Microsoft Graph delegated send helper. |
| `static/index.html`, `static/chat.css` | Current page structure and responsive visual design. |
| `static/chat.js`, `static/history.js`, `static/voice.js` | Chat rendering/progress/approvals, history and usage UI, and dictation. |
| `main.py`, `app/erpnext/sample.py` | Separate command-line/offline invoice-linked example. |
| `tests/` | Unit and browser-logic tests; most external services are mocked. |

## 11. Example walkthroughs

### See three potential cases

1. Ask **“Give me 3 POs”**. The response shows up to three qualifying CF25 cases that have no exact active ERPNext PO, linked invoice, or POC draft, with 18 result columns.
2. Ask **“Show 3 ERPNext POs”** to explicitly query recent ERPNext PO documents. These are separate data sets; seeing one recent ERPNext demo PO does not reduce the Databricks case count to one.
3. Select a CF25 row or ask **“Show corresponding data for CF25/PO57910”**. The backend searches for an exact ERPNext reference and checks the supplier before it calls the records a match.

### Prepare a standalone POC draft

1. Enable the local POC configuration and custom fields; ensure the local ERPNext permissions and JOD payable account are ready.
2. Ask **“Review POC draft for CF25/PO57910”** (or use the row button). The backend reads the current case and checks for linked ERPNext invoices and earlier POC records.
3. Read the supplier, gross overbilling, earlier JOD adjustment, net proposed recovery, demo accounting setup, and limitations in the review card.
4. Click **Approve draft** once. The backend rechecks both systems, optionally creates the supplier, creates one unposted return, and verifies it. **Reject** creates nothing.
5. Open the ERPNext link and inspect the new draft and 13 custom fields. Do not submit the demo record.

### Prepare and send one internal email test

1. Select the verified, unposted POC debit note and ask **“send a mail”**.
2. Check the internal recipient, subject, and message. Use **View PDF attachment** to inspect the PDF in the chat viewer, then **Back to chat** to return to the pending decision. No mail has gone out yet.
3. Click **Send internal test email** once. The backend rereads the draft, rebuilds the PDF, and sends through the configured provider.
4. Check Sent Items and Inbox/Junk. A “submitted for delivery” result is not proof of inbox receipt.

### Ask a follow-up safely

After a row list, ask **“What is the buyer for the second one?”** or **“Show its corresponding ERPNext data.”** The backend uses visible row IDs and the selected record. If two possible records exist, provide an exact ID. A new chat or expired temporary state requires a fresh selection before a financial action.

## 12. Safeguards, limitations, and troubleshooting

### Safeguards built into the POC

- Drafts need a visible preview and explicit approval. Approval tokens expire after ten minutes and are removed after use.
- The model's tool schema exposes reads, draft review, and email preview; server code owns every ERPNext write and email send.
- A draft approval rechecks the relevant source records and duplicate conditions. A created draft is read back before it is reported as verified.
- Email uses another approval, an internal recipient allowlist, a checked unposted draft, and a regenerated PDF.
- Local POC writes are restricted to local ERPNext; remote ERPNext access requires HTTPS.
- Source rows and model output are treated as data. The UI builds safe text elements instead of inserting model HTML.

### Important limits to understand

- This is a **single-user local POC**, not a production authentication, authorization, audit, reconciliation, or posting system. The custom `X-Local-Chat` header and cookies are not enterprise identity controls.
- Chat history is plaintext in a local SQLite file. The browser owner cookie controls which threads the UI finds, but anyone who can read the database or browser profile may see saved business data.
- Some conversation data, selected IDs, supplier names, and amounts are sent to Groq when the model is used. Do not enable the key if that data must stay within your environment.
- The ERPNext standalone POC record has no original ERPNext PO or posted invoice. It uses demo item `M1001`, a demo payable account, and an illustrative FX rate. It is not ready for real posting or supplier settlement.
- Databricks candidate rules intentionally narrow the population to CF25, equal-quantity cases with a positive JOD net amount. Cases outside those rules do not appear in this list, even if another investigation might find an issue.
- A model answer can still misunderstand a question. Check source labels, exact IDs, amounts, and ERPNext documents before acting. The app has no live web/news tool.
- A mail provider's acceptance does not guarantee delivery. A failed or ambiguous response after a send should be checked in the mailbox before retrying.

### Common symptoms

| Symptom | Check |
| --- | --- |
| Browser says connection refused on `127.0.0.1:8941` | Start `chat.py`; verify one Waitress listener on port 8941 and reload the page. |
| Chat says keyword mode | Check `GROQ_API_KEY` in local `.env` and restart the process. Direct lookup routes may still work. |
| Databricks lookup is slow or fails | Check warehouse availability, hostname, HTTP path, PAT, network access, and the hard-coded view names. An uncached query can wait on the remote service. |
| ERPNext shows only one recent PO | That is the returned ERPNext recent list, not the Databricks CF25 case list. Say “Databricks POs” or “top PO cases” for warehouse candidates. |
| Draft proposal is blocked | Check exact PO/invoice links, supplier, quantities, adjustment history, local POC flag, required custom fields, and ERPNext permissions. The response should name the relevant blocker. |
| Approval expired | Review the record again to obtain a fresh preview; do not reuse an old archived approval. |
| Email did not appear | Check the configured internal recipient, domain, Outlook account/consent or SMTP settings, Sent Items, Inbox, and Junk. Verify whether a previous attempt was accepted before retrying. |
| Groq usage panel is empty | It only contains rate-limit headers observed from this server process after model responses. |
| Voice does not start | Allow microphone access, verify browser recording support and Groq configuration, or type the question. |

## 13. Tests and next steps

The test suite covers routing and exact list counts, model tool validation, uncertainty, chat context, cross-system mapping, draft approval and replay protection, supplier creation, Databricks cache behavior, internal email preview/send conditions, and voice UI behavior. Most tests replace ERPNext, Databricks, Groq, and mail with mocks; they establish application behavior without creating live financial documents or sending mail.

Run the automated checks from the repository root:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests
node tests/voice.test.cjs
node --check static/chat.js
```

Before any production use, the business and engineering teams would need to replace demo accounting values, confirm source currency and FX, define approved supplier and contract evidence, reconcile Databricks against ERPNext at a documented grain, establish proper roles and audit trails, decide how posted debit notes are controlled, and replace the internal-only email simulation with an approved supplier communication process. Those are **future controls**, not capabilities claimed by this POC.

---

**Start here as a business reader:** read sections 1, 4, 6, 7, and 11. **Start here as a developer:** read sections 3, 5, 9, 10, and 12, then follow the code map and tests.
