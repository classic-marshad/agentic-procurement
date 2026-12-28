# LedgerMind: Architecture and Design

## LedgerMind feature branch addendum (28 December 2026)

LedgerMind is the application name. Its dashboard is served at `/` as a single-page POC based on `ui-reference/`. It uses `static/ledger/` for presentation and `app/ledgermind/` for API, investigation, SQLite journal, and assistant logic. The previous chat is still served at `/legacy-chat`. This addendum describes the new feature; the historical architecture below documents the prior chat behavior.

```mermaid
flowchart LR
  UI[LedgerMind dashboard] --> API[Local Flask ledger API]
  API --> G[LangGraph investigation]
  G --> D[Databricks candidate and detail queries]
  G --> E[ERPNext reconciliation]
  API --> S[(Local SQLite journal)]
  API --> W[Session-bound Process run]
  W --> E
  W --> P[ERPNext submitted PDF]
  W --> M[Internal test mail service]
```

The graph has three deterministic nodes: Procurement Intelligence validates Databricks AP JOD values; Reconciliation checks the purchase report, ERPNext supplier, PO, invoice, and existing adjustments; Recovery Advisor determines case eligibility. No LLM participates. Each node logs only its name, duration, state, and error type. Source identifiers and confidential evidence are not logged by the graph.

The warehouse SQL in `app/databricks/queries.py` remains the source of AP net potential recovery: JOD overbilling less existing debit-note adjustments. It now also requires invoice value to exceed PO value in both source and JOD columns. The UI formats verified JOD values to three decimals. The AP view currently supplies `grn_qty = 0` for CF25 rows, so discovery matches ordered and invoiced quantity, while reconciliation requires a unique purchase-report line with verified receipt quantity, invoice reference, supplier, and rate. In an aggregate-only read-only diagnosis of the filtered top 20, 18 candidates had multiple purchase-report rows per PO and 2 lacked a derivable invoice rate. They remain Blocked until source mapping can be made unambiguous. A linked case becomes Ready only when its validated ERPNext correction equals the JOD warehouse amount. Standalone CF25 POC drafts use a demo item and illustrative conversion and are never eligible for automated submission.

`app/ledgermind/store.py` persists cases, audit events, runs, and each run's case stages. One Process POST atomically binds exact IDs, JOD amounts, and case versions to the local browser session; duplicate or overlapping starts are rejected. `app/ledgermind/processing.py` executes the linked path sequentially per case: revalidate warehouse and ERPNext; create and read back a draft; verify supplier, source invoice, return account, item accounting dimensions, amount and no stock movement; submit through `frappe.client.submit`; read back `docstatus = 1`; download ERPNext's own PDF; send the deterministic notice to the configured internal test recipient; record provider acceptance. A failure in one case does not stop the rest. Unknown write and mail outcomes become Unconfirmed, and interrupted runs become Unconfirmed after restart. Safe retry is limited to a known draft-verification or rejected-submission state, a submitted document awaiting PDF, or a mail provider response that definitively says nothing was sent. An uncertain submission or mail send is never blindly retried. Submission and email acceptance are not cash recovery.

LedgerMind needs no separate access token. The server accepts only local requests. Mutations require a session CSRF header and same-origin request. Automated posting and mail are disabled unless `LEDGERMIND_AUTO_PROCESS=1`, ERPNext is on localhost, and the authorized internal test mailbox is configured. The Process click is the single explicit authorization for the displayed batch. This is a single-user localhost POC, without organizational identity or production access audit, and must not be exposed on a network. SQLite contains financial details and must be protected at the OS level. External Groq transport raises a privacy error. Common assistant questions are answered deterministically; an optional loopback Ollama classifier receives only the question, never case data, and only selects a deterministic answer type. No Google Fonts or other third-party frontend requests are used.

Known limits: the homepage scans the top 20 current candidates, not the entire warehouse. The currently diagnosed top cases are blocked by purchase-report ambiguity. No live submission or mail delivery has been run or verified by automated tests. ERPNext print rendering, return accounting, integration-user permissions, and Outlook delivery still need controlled local POC verification. A standalone adjustment needs a real original ERPNext invoice and approved currency/accounting mapping before it can be posted. Provider acceptance does not prove inbox delivery. The optional local LLM classifier has mocked tests; no installed local model was evaluated. No read-only MCP connectors or admin dashboard were added.

The sections below document the historical chatbot workflow. Its separate draft and email approval rules remain in `/legacy-chat`; they do not describe the dashboard Process action.

**Implementation reference:** repository state on 22 December 2026  
**Audience:** business reviewers, developers, testers, and operators  
**System type:** single-user, locally hosted procurement proof of concept

This historical section distinguishes a calculated recovery candidate, an ERPNext draft, a posted accounting adjustment, and an email accepted for delivery. They are different events. The legacy chatbot creates only unposted debit-note drafts and sends only separately approved internal test email.

## 1. Executive overview

The application lets a user ask procurement questions in a browser chat. It reads purchase and AP data in Databricks, performs exact presence checks in ERPNext, explains potential overbilling, and can prepare a reviewed debit-note draft. Groq interprets questions when configured, but Python code owns the actual data access, validation, approval, ERPNext write, and mail send.

The default question path is intentionally narrow: normal PO, invoice, receipt, supplier, and overbilling questions use purchasing data first. Default CF25 PO results exclude POs with an exact active ERPNext PO, linked invoice, or local POC reference. Full ERPNext document reads require an explicit ERP or ERPNext request, except where a user asks to review or create a draft and the business validation requires those reads. Debit-note document lists require an explicit ERPNext source because those documents live in ERPNext.

**Principal outcomes:**

1. A read-only answer with source-labelled rows and an explanation.
2. A review preview that requests an explicit decision and expires after ten minutes.
3. An unposted ERPNext Purchase Invoice return after approval and readback verification.
4. A separate editable email preview and PDF, followed by a separate internal-only send approval.

### Terms and status boundaries

| Term | Meaning here |
| --- | --- |
| PO | Purchase order. `CF25/PO...` identifies a Databricks source PO; `PUR-ORD-...` identifies an ERPNext PO. |
| GRN | Goods receipt note; the purchase report supplies a receipt reference and quantity. |
| AP | Accounts payable. The AP report provides paid, payable, adjustment, and JOD measures. |
| Debit note | An ERPNext `Purchase Invoice` with `is_return = 1`. |
| Unposted draft | `docstatus = 0`; the app never submits it. |
| Potential recovery | A calculated candidate amount in JOD. It is not cash collected, an accepted supplier claim, or a posted ledger entry. |
| Local POC | Standalone demo return for a CF25 PO absent from ERPNext; uses illustrative accounting values. |

## 2. Context and deployment architecture

```mermaid
flowchart LR
    U[User and browser] -->|HTTP 127.0.0.1:8941| W[Waitress]
    W --> F[Flask chat.py]
    F --> R[LangGraph request workflow]
    R --> A[Groq agent adapter]
    R --> D[Databricks connector and SQL]
    R --> E[ERPNext REST client]
    F --> H[(SQLite chat history)]
    F --> P[ReportLab PDF]
    F --> M[SMTP or Outlook Graph helper]
    A -->|HTTPS| G[Groq API]
    D -->|SQL warehouse| DB[(AP and purchase report views)]
    E -->|REST| ERP[(ERPNext)]
    M --> MAIL[Internal test mailbox]
```

The server is one Python process bound to `127.0.0.1:8941` by Waitress. Flask serves the static browser application and JSON endpoints. LangGraph builds a small state machine per new question. Its checkpointer and active approval state live in process memory. Chat turns are persisted separately in SQLite. Databricks, ERPNext, Groq, and mail are external dependencies; no local database mirrors their business records.

### Layers and ownership

| Layer | Files | Responsibility |
| --- | --- | --- |
| Browser | `static/index.html`, `chat.css`, `chat.js`, `history.js`, `voice.js`, `scene.js` | Render chat, tables, activity, draft/email decision controls, history, responsive layout, and microphone input. |
| HTTP and orchestration | `chat.py` | Validate local requests, route questions, manage temporary state, invoke graph, expose progress and archive endpoints. |
| Model adapter | `app/agent.py` | Groq chat/transcription calls, tool schema, argument checking, fallback, grounding checks, quota snapshot. |
| Warehouse | `app/databricks/client.py`, `queries.py`, `analytics.py` | Connect to SQL warehouse, run fixed candidate queries, validate bounded read-only exploratory SQL. |
| Purchase system | `app/erpnext/client.py`, `debit_note.py`, `poc.py`, `fields.py` | Read ERPNext, check exact references and eligibility, create/read back drafts, define custom fields. |
| Cross-system reference | `app/mapping.py` | Resolve visible or selected IDs and verify links between source PO and ERPNext documents. |
| Local persistence | `app/history.py` | Store and retrieve chat turns without reusable approval tokens. |
| Communications | `app/notifications/email.py`, `attachment.py`, `send_outlook.ps1` | Internal recipient validation, editable mail preview, PDF, Outlook/SMTP send. |
| Separate CLI example | `main.py`, `app/erpnext/sample.py` | Offline sample or command-line invoice-linked workflow; this is not the browser entry point. |

### Trust boundaries

The browser is a presentation and intent surface, not an authority for amounts or permission. The model is an interpreter and writer, not an approver. Databricks rows are external evidence. ERPNext is the document system, but a remote document may change between preview and approval. The backend therefore rechecks at the action boundary. The mail provider's acceptance means a send request was accepted; delivery is not guaranteed.

## 3. Technology stack and why each part exists

| Technology | Use in this repository |
| --- | --- |
| Python | Backend, validation, numerical checks, and integration code. |
| Flask 3.x | Local HTTP endpoints, session cookie, static page, JSON responses. |
| Waitress 3.x | WSGI server listening on localhost. |
| LangGraph 1.x | `route -> resolve_po -> approval` workflow with `interrupt` and `Command(resume=...)`. |
| LangChain Core | Tool wrappers for fixed Databricks functions. |
| Groq HTTP API via `requests` | Chat completions, tool selection, fallback model, audio transcription. |
| Databricks SQL Connector | Parameterized SQL queries against two warehouse views. |
| SQLGlot | Parse and validate optional model-proposed read-only SQL. |
| ERPNext/Frappe REST API | Resource reads and writes with token authentication. |
| SQLite | Local plain-text conversation archive. |
| ReportLab | PDF summary attached to a verified standalone POC draft. |
| SMTP/TLS or Microsoft Graph PowerShell module | Optional internal test mail send. |
| Browser HTML/CSS/JavaScript | Chat UI, client-side state, polling, history, audio recording. |
| `python-dotenv` | Read local `.env` integration settings. |
| `truststore` | Certificate trust support for Groq requests. |
| Python `unittest`, Node.js test runner | Mocked backend tests and voice UI tests. |

There is no JavaScript build pipeline or frontend package manifest. The browser receives static files directly from Flask. The Python dependency set is in `requirements.txt`.

## 4. Request lifecycle and state

```mermaid
sequenceDiagram
    participant UI as Browser
    participant API as Flask
    participant LG as LangGraph
    participant AI as Groq
    participant WH as Databricks
    participant ERP as ERPNext
    participant SQL as SQLite
    UI->>API: POST /chat question, thread UUID, request UUID
    UI->>API: GET /chat/progress/request UUID
    API->>LG: route(question, selected ID, visible IDs, recent turns)
    opt Groq configured
      LG->>AI: bounded context and approved tool schemas
      AI-->>LG: tool call or direct response
    end
    opt Warehouse answer
      LG->>WH: fixed query or validated SELECT
      WH-->>LG: source rows
      LG->>ERP: exact document-name presence checks
      ERP-->>LG: present or absent
    end
    LG-->>API: source-labelled reply and optional rows
    API->>SQL: save sanitized turn
    API-->>UI: JSON reply
```

1. `GET /` creates a Flask session ID and a long-lived local `chat_owner` cookie. The browser creates thread and request UUIDs.
2. `POST /chat` checks JSON, session, thread/request ID syntax, and `X-Local-Chat: 1`. It creates or restores short-lived in-memory conversation state.
3. The backend supplies the graph with the current question, selected document, visible row IDs, recent chat evidence, and verified drafts from this session.
4. `route` handles exact UI intents and fallback rules, or asks Groq to choose a permitted tool when configured. `resolve_po` is used for draft requests that name a PO. `approval` runs only after a case has been prepared.
5. Tool results carry source labels, narrative text, columns, rows, optional links, and structured review data. The UI renders these as text and table elements.
6. `remember` retains at most eight recent exchanges in memory. Saved history is also read back for an existing thread; its `reply` payload has approval capabilities removed.

### Temporary state and expiration

| State | Storage | Lifetime/behavior |
| --- | --- | --- |
| Current selection and visible IDs | `conversations` dictionary in the process | One hour idle expiry; lost on process restart. |
| Draft approval graph and token | `pending` dictionary plus LangGraph `InMemorySaver` | Ten minutes; consumed on approve/reject; replaced by a new unrelated question. |
| Email preview and token | Conversation memory | Ten minutes; consumed on send or rejection. |
| Progress stages | `progress_updates` dictionary | Last five stages per request; old entries purged. |
| Conversation turns | `instance/history.sqlite3` | Persist until deleted; no approval token, email preview, or audio is archived. |
| First-page Databricks case cache | `app/databricks/client.py` process memory | Up to 30 seconds for unfiltered first-page queries by limit. |

The app is designed for one local operator. Process memory is part of the approval protocol, so a server restart invalidates outstanding reviews. SQLite history restores discussion context, not authority to act.

## 5. Intent, model, and source routing

### Default source policy

The current backend routes ordinary purchase-order, invoice-reference, receipt-reference, supplier, and overbilling requests to Databricks. It uses exact ERPNext checks to exclude records with active ERPNext presence. A user can explicitly ask for ERPNext PO, invoice, receipt, debit-note, or linked-document details. A request to prepare a draft necessarily starts ERPNext verification, regardless of the default read policy.

| User intent | Primary behavior |
| --- | --- |
| `Give me 3 POs` | Rank Databricks CF25 cases and show up to three after exact ERPNext exclusion. |
| `List invoices` | Show Databricks purchase-report invoice references after PO exclusion. These are references, not ERPNext invoices. |
| `List receipts` | Show Databricks GRN references after PO exclusion. |
| `Show 3 ERPNext POs` | Read recent ERPNext PO documents, limited to three. |
| `Show ERPNext debit notes` | Read ERPNext Purchase Invoice returns. |
| `Show debit notes` | Ask for an explicit ERPNext source. |
| `Review POC draft for CF25/PO...` | Build a live standalone POC proposal if enabled and eligible. |
| `Create a debit note for ACC-PINV-...` | Validate the linked invoice path and interrupt for approval. |
| General writing/explanation | Groq direct answer when configured. |

The request count is constrained to 1-50. A list returning fewer rows does not claim that the complete source has only that many records. Page handling is bounded; the standalone candidate scan stops after 150 source rows. For a PO-specific request, the backend uses an exact identifier and rejects an ambiguous or missing match.

### Groq agent behavior

`app/agent.py` sends a system policy, a bounded recent conversation, the question, selected ID, and visible IDs. The first model turn requires a tool choice and disables parallel calls. Tool calls are JSON-validated against individual schemas. A requested document ID must appear in the question or known evidence. At most four tool calls are accepted; duplicate identical queries are stopped. The backend may override a model's tool selection to enforce the source policy.

For live facts, a tool returns source evidence. The model can then summarize it. Generated ERPNext-style IDs and explicit JOD/INR amounts are checked against available evidence before the answer is shown. If the answer cannot be grounded, the UI receives uncertainty wording. These checks are a guardrail; a business reviewer must still inspect the source row and underlying document.

The default models are `openai/gpt-oss-120b` and `openai/gpt-oss-20b` on Groq. A 429 with a short retry time can be retried once for that model request; otherwise the adapter tries the fallback model. A malformed success response can also trigger fallback. Completed tool actions are outside the model retry function, so a model retry does not reissue an ERPNext draft or email send. The server records model name, status, and rate-limit headers rather than prompts or records in its model log. `/mode` exposes the latest quota snapshot to a local operator; the business UI currently does not display a usage panel.

If `GROQ_API_KEY` is absent, deterministic keyword rules handle a limited set of requests. Some model failures can also fall back to a recognized purchasing-data list request. The non-model path has less language flexibility.

## 6. Databricks data model and calculations

The two hard-coded sources are `dbw_lakehouse_we_uat.platinum.vw_rpt_ap` and `dbw_lakehouse_we_uat.platinum.vw_rpt_purchase_report`. `vw_rpt_ap` supplies PO-level AP measures. The purchase report supplies line/reference details such as invoice number, GRN, item, dates, and unit values. Their schemas and catalog names are environment-specific.

### Standard candidate predicate

The fixed candidate SQL requires a PO number beginning `CF25`, positive PO quantity and source PO value, `po_total_qty = grn_qty = invoice_quantity`, and positive net potential recovery. An exact PO or supplier substring can narrow the search. The query sorts by net recovery descending. The server then checks each candidate's exact ERPNext presence before presenting it as absent from ERPNext.

### Calculation definitions

```text
gross_overbilled_JOD = COALESCE(paid_value_JOD, 0)
                       + COALESCE(AP_Value_JOD, 0)
prior_adjustment_JOD = COALESCE(AdjustedDN_JOD, 0)
net_potential_recovery_JOD = gross_overbilled_JOD - prior_adjustment_JOD
overbilling_percent = 100 * gross_overbilled_JOD / po_total_value_JOD
source_invoice_minus_po = invoice_value - po_total_value
```

`AP_Value_JOD` is negative in the report's convention. The JOD recovery is not the same as `invoice_value - po_total_value`, which is only a source-basis comparison. The percentage calculation needs a positive JOD denominator. A prior adjustment reduces potential recovery. The result is a candidate and may need commercial review before any real-world use.

For percentage-range supplier results, the range applies to individual PO rows first; the backend then groups qualifying, ERPNext-absent POs by supplier. The current percentage and supplier-group paths use the first 50 matching purchase rows before grouping, so a result can be a bounded sample rather than an all-supplier total. Standard case paging scans at most 150 rows for absence filtering.

### Thirteen evidence fields copied to a POC draft

| # | Databricks key | Meaning |
| --- | --- | --- |
| 1 | `po_number` | External PO reference. |
| 2 | `supplier_name` | Source supplier, checked against an enabled ERPNext supplier. |
| 3 | `buyer_name` | Buyer. |
| 4 | `po_total_qty` | Ordered quantity. |
| 5 | `po_total_value` | PO amount in unspecified source basis. |
| 6 | `grn_qty` | Received quantity. |
| 7 | `invoice_value` | Invoiced amount in unspecified source basis. |
| 8 | `invoice_quantity` | Billed quantity. |
| 9 | `overbilled_value` | Invoice minus PO in source basis. |
| 10 | `overbilling_pct` | Gross JOD overbilling divided by PO JOD value. |
| 11 | `overbilled_JOD` | Gross AP-derived JOD candidate. |
| 12 | `debit_note_already_raised_JOD` | Earlier JOD adjustment. |
| 13 | `net_potential_recovery_JOD` | Gross less earlier adjustment. |

The UI also shows PO value JOD, invoice value JOD, AP value JOD, paid value JOD, and balance payable JOD. The 13 copied fields become `custom_dbx_*` read-only Purchase Invoice custom fields in the local ERPNext demo. The code installs a section and layout breaks alongside them. The source report does not provide a reliable currency label for every non-JOD value, so these are labelled as source-basis amounts.

### Invoice-detail confidence

The detail query combines AP cases with purchase-report lines. A derived invoice unit rate is provided only for a single line whose PO, supplier, ordered/received/invoiced quantities, PO amount, invoice number, and GRN number agree. Otherwise the rate is missing and the result is ambiguous. The browser should never treat a repeated PO row as an additional independent recovery amount.

### Ad hoc analytics boundary

The model can propose a SELECT for other report questions. `sqlglot` parses one statement, rejects write/DDL commands, recursive CTEs, parameters, unsupported functions, and tables outside the two approved views. The server wraps the statement with a 50-row limit and stringifies/truncates cell values. An ad hoc query is read-only evidence; it cannot authorize a draft. If it exposes a `po_number` column, the backend applies exact ERPNext absence filtering to those rows. Query result fields that omit PO numbers cannot support that row-level absence check, so interpretation must respect the returned columns.

## 7. ERPNext document model and matching

ERPNext REST calls use `Authorization: token <API_KEY>:<API_SECRET>`. The client reads resource endpoints and posts a Purchase Invoice or Supplier only in approved workflows. Remote ERPNext URLs must use HTTPS; localhost HTTP is allowed. Requests have a 15-second timeout and do not follow redirects.

`Purchase Order`, `Purchase Receipt`, `Purchase Invoice`, and `Supplier` are relevant DocTypes. A debit note is queried as a Purchase Invoice return. Cancelled documents (`docstatus = 2`) are excluded from recent lists and duplicate checks where appropriate.

An external `CF25/PO...` is not automatically an ERPNext `PUR-ORD-...`. Exact matching can use an ERPNext PO name, an invoice item's `purchase_order`, a custom Databricks PO field, or the standalone `bill_no = POC-<po>`. Matching also checks supplier identity and current source rows. Similar names or equal amounts alone are insufficient. If several invoices are linked, the user must choose an exact record. The default absence check asks ERPNext for document names only; it avoids a full ERPNext record read for ordinary purchase-data questions.

## 8. Debit-note workflow A: invoice-linked ERPNext return

```mermaid
flowchart TD
    A[Explicit invoice or PO draft request] --> B[Read submitted invoice, PO, receipt]
    B --> C{One line and exact links, supplier, company, item, units, quantity?}
    C -->|No| X[Block with reason]
    C -->|Yes| D{Untaxed, undiscounted and billed rate above PO rate?}
    D -->|No| X
    D -->|Yes| E{Existing active return?}
    E -->|Yes| X
    E -->|No| F[Show preview and wait for approval]
    F -->|Reject or expiry| X
    F -->|Approve| G[Re-read all documents and adjustments]
    G --> H[Create unposted no-stock return]
    H --> I[Read back and verify draft]
```

`app/erpnext/debit_note.py` requires a non-return source invoice and one line in each submitted invoice, PO, and receipt. Supplier, company, currency, item code, quantity, UOM, and conversion factor must match. The invoice item must point to the exact PO and receipt lines. Quantity and both rates must be positive, with billed unit rate greater than PO unit rate. Invoice and PO totals must fit the simple untaxed, undiscounted single-line case. Any existing non-cancelled return against the invoice blocks another draft.

The proposed price correction is `qty * (billed_rate - PO_rate)` in the source invoice currency. After the user approves the preview, the backend acquires a process-local lock, reruns investigation, verifies the case has not changed, creates `Purchase Invoice` with `is_return = 1`, `docstatus = 0`, `return_against` set, `update_stock = 0`, a negative quantity, and the price-difference rate. It reads the new document back and checks identity, status, supplier/company/currency, item link, and negative total. A readback failure is reported as **unconfirmed** and instructs checking ERPNext before retrying.

If the source PO is CF25, an additional Databricks invoice-detail match must confirm PO, supplier, item, invoice number, quantities, unit rates, and no previous JOD adjustment. The app does not submit or post this return.

## 9. Debit-note workflow B: standalone local CF25 POC

This path is enabled only with `ERPNEXT_LOCAL_POC=1` and an ERPNext base host of `localhost`, `127.0.0.1`, or `::1`. It demonstrates a case whose external CF25 PO and linked invoice are absent from local ERPNext.

**Proposal checks:** one exact current Databricks row; printable usable supplier name; finite numeric fields; equal positive ordered, received, and invoice quantities; positive PO source and JOD values; positive gross and net recovery; nonnegative prior adjustment; `gross - adjustment = net` to JOD 0.01; no active exact ERPNext source PO or invoice; no existing non-cancelled POC bill reference; valid Company, JOD payable Account, and item. The backend looks for one enabled exact-name supplier. If none exists, the preview states that approval will create one.

**Approval checks and payload:** the backend re-fetches the full snapshot under a lock and compares it with the preview. It rechecks duplicates and setup, then optionally creates the supplier and creates one unposted standalone Purchase Invoice return. The payload uses `bill_no = POC-<po>`, company `ERPNEXT_POC_COMPANY` (default `Classic Technologies`), payable account `POC Creditors JOD - CTeBS`, item `M1001`, currency JOD, negative quantity one, and rate equal to net potential recovery. It uses illustrative conversion `130 INR/JOD`, no tax, no stock update, and remarks that say demo only. There is no `return_against` source invoice and no PO link on the item.

The app then reads the draft back, verifies all 13 custom fields, amount, status, supplier, currency, bill reference, item, account, and absence of stock or linked invoice. A failure after a POST is **unconfirmed**: the user must inspect ERPNext before attempting another action. No automatic rollback or posting exists.

The 13 custom fields can be installed in a local Frappe Docker demo with `python -m app.erpnext.fields`. That helper assumes backend container `frappe_docker-backend-1` and site `frontend`; these values are not portable to every ERPNext setup.

## 10. Email, PDF, and voice flows

### Internal supplier-review email

A user can ask to prepare an email after selecting a verified unposted POC return. The backend rereads the ERPNext draft and checks return status, no original invoice, `POC-` bill reference, supplier, JOD currency, no stock movement, and recovery equal to the negative draft total. It creates an internal test recipient from configuration, a subject, an editable message, HTML, and a PDF preview. The recipient and attachment are server-owned; user edits can change subject and body only. Body validation preserves the exact PO, draft ID, and JOD amount.

`POST /email-improve` can ask Groq to improve the message wording while preserving the required facts. The returned text is revalidated. This endpoint does not send mail. `GET /email-attachment/<token>` rebuilds the PDF from the current draft while the preview token is valid; it rejects changed draft details.

Only a later **Send internal test email** approval consumes the email token. The backend rereads the draft, validates the preview again, generates the PDF, and sends through configured SMTP/TLS or the Windows PowerShell Microsoft Graph helper. Recipients must equal the configured test address and domain. Outlook needs delegated `Mail.Send` and the signed local Graph Authentication module. Mail acceptance is reported separately from inbox delivery. If delivery is unconfirmed, inspect Sent Items and the test mailbox before retrying.

The invoice-linked draft path can optionally send a configured Finance test notification after draft creation. That notification and the supplier-review email are distinct flows.

### PDF content

`app/notifications/attachment.py` uses ReportLab. The PDF includes the ERPNext draft ID, supplier, source PO, item, potential JOD recovery, demo/unposted disclaimer, and all 13 Databricks custom fields. The renderer rejects records that are not unposted POC returns or lack required fields.

### Voice input

The browser records supported WebM, MP4, or Ogg audio and sends it to `POST /transcribe`. The endpoint requires a local session and `X-Local-Chat`, caps audio at 16 MiB, and calls Groq transcription. The resulting text is editable in the composer. Voice text is a question, never an approval decision.

## 11. Browser UX and HTTP API

The responsive UI has a conversation sidebar, chat messages with source labels and evidence tables, a fixed composer, an agent-status panel, and draft/email approval controls. Rows can be selected for follow-up. The UI polls `/chat/progress/<request_id>` for actual backend stages. A failed model response is marked as an interrupted request. Theme preference is kept in browser storage. The current UI does not surface Groq rate-limit headers, though `/mode` includes them.

| Method and endpoint | Purpose |
| --- | --- |
| `GET /` | Serve UI and initialize session/owner cookies. |
| `GET /mode` | Mode, transcription availability, latest observed model quota. |
| `POST /chat` | Question, chat reset, draft approve/reject, email approve/reject. |
| `GET /chat/progress/<request_id>` | Last backend progress stages. |
| `POST /transcribe` | Convert audio to editable text. |
| `POST /email-improve` | Improve validated draft email wording through Groq. |
| `GET /email-attachment/<token>?thread=...` | Inline current POC PDF during email preview. |
| `GET /history` | List archived threads for the local owner. |
| `GET /history/<thread>` | Read archived turns. |
| `DELETE /history/<thread>` | Delete local archive turns for a thread. |

These endpoints are local application routes, not a public multi-user API. Most require the session, owner cookie, and/or `X-Local-Chat: 1`. The header and cookies are local access checks, not enterprise authentication.

## 12. Security, privacy, reliability, and operational limits

**Actions and approval.** A model tool call cannot approve a draft or send email. Approval is represented by a server-generated token bound to a temporary graph or email preview. The token expires after ten minutes and is consumed once. A new question invalidates a pending draft review. Financial writes are revalidated from live records and read back. The process-local lock reduces duplicate creation within one server process; it is not a distributed transaction lock.

**Data handling.** `.env` is git-ignored and holds secrets locally. SQLite history stores questions and displayed business data in plain text. The owner cookie lets the browser reopen its threads, but someone with filesystem or browser-profile access can see the data. When Groq is enabled, relevant questions, recent context, selected IDs, and tool evidence may leave the local environment for Groq. Model logs avoid raw prompts, records, and keys, but other service logs are governed by their own systems.

**HTTP boundary.** Flask trusts only `localhost` and `127.0.0.1` hosts, uses SameSite Strict session cookies, and binds Waitress to loopback. A random Flask secret is generated on server start, so sessions expire after restart. ERPNext remote URLs need HTTPS. The browser renders source text as text nodes and HTML mail content is escaped.

**Read-only analytics.** SQL validation limits one SELECT to two views, an allowlist of functions, and 50 result rows. This is an application guardrail, not a substitute for a least-privilege Databricks credential. Fixed SQL and custom SQL both need source-quality review.

**Failure semantics.** A zero-row search is not proof of universal absence. The exact ERPNext check must succeed before a PO is presented as absent. Databricks/ERPNext service failures should produce uncertainty or an error. A draft POST followed by failed readback may have created a draft; the app reports it as unconfirmed. A mail provider error after an attempted send may also be ambiguous. Check the source system before retrying.

**POC constraints.** The app has no enterprise login, role-based authorization, immutable audit trail, reconciliation job, posting workflow, or production currency conversion. The standalone path uses a demo item, account, and FX rate. It should not be submitted or used as a financial posting. The current single-user process-memory design is not a multi-worker deployment architecture.

## 13. Configuration and local operation

```powershell
cd C:\Projects\agentic-procurement
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
# Fill the local .env with the integrations you intend to use.
.\.venv\Scripts\python.exe chat.py
```

Open `http://127.0.0.1:8941/`. The existing checkout may already contain `.venv` and `.env`, in which case only the final command is needed. Start local ERPNext before attempting ERPNext reads or drafts. Stop the server with Ctrl+C.

| Environment setting | Purpose |
| --- | --- |
| `DATABRICKS_SERVER_HOSTNAME`, `DATABRICKS_HTTP_PATH`, `DATABRICKS_TOKEN` | SQL warehouse location and credential. |
| `ERPNEXT_BASE_URL`, `ERPNEXT_API_KEY`, `ERPNEXT_API_SECRET` | REST base URL and token credentials. |
| `ERPNEXT_LOCAL_POC` | `1` enables local standalone POC draft path. |
| `ERPNEXT_POC_COMPANY` | Company used for POC draft, default `Classic Technologies`. |
| `GROQ_API_KEY` | Enables model and transcription; empty gives keyword mode. |
| `GROQ_MODEL`, `GROQ_FALLBACK_MODEL` | Primary and fallback Groq model names. |
| `INTERNAL_TEST_DOMAIN`, `SUPPLIER_TEST_EMAIL` | Internal supplier-review test recipient restriction. |
| `FINANCE_TEST_EMAIL` | Optional internal Finance notification recipient. |
| `SUPPLIER_MAIL_PROVIDER` | `outlook` or SMTP path. |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_FROM`, `SMTP_USER`, `SMTP_PASSWORD` | SMTP/TLS settings. |

The ERPNext POC setup additionally needs the configured Company, `POC Creditors JOD - CTeBS` payable account in JOD, item `M1001`, the 13 custom fields, and Supplier read/create permission where creation is expected. The Databricks warehouse credential needs access to the two hard-coded views. Outlook setup needs `instance/graph-2.42.0` and a signed-in Microsoft account matching the test recipient.

## 14. Testing and verification

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -q
node tests/voice.test.cjs
node --check static/chat.js
```

The Python tests cover routing, context, exact reference handling, model failover, read-only analytics, warehouse cache, ERPNext errors, POC and linked draft decisions, email behavior, and replay prevention. Most integration calls are mocked; a passing suite does not prove live Databricks, ERPNext, Groq, SMTP, or Graph configuration. The Node test covers browser voice behavior. At the time of this document, the Python suite has 90 passing tests in the checked-out environment.

For a live smoke test, start the server, load `/`, check `/mode`, query a known Databricks CF25 case, ask for an explicitly named ERPNext record, and inspect the source labels and exact IDs. A live draft/email test should use the local demo setup and an internal test mailbox only.

## 15. Code navigation and extension points

Start with `chat.py` for request and graph flow. Follow `model_tool` to see which tools the model can use and what the server enforces. Follow `app/databricks/queries.py` for business math, `app/erpnext/debit_note.py` and `poc.py` for the two financial workflows, and `app/notifications/email.py` for the communications boundary. `PROJECT_GUIDE.md` provides a business walkthrough. The [change guide](CHANGE_GUIDE.md) identifies exact edit points and tests for future query or rule changes, while this document focuses on end-to-end design and implementation detail.

Changing the default source policy requires synchronized updates to `route`, `model_tool`, `lookup`, model instructions, tests, and user-facing explanations. Changing candidate math requires a shared review of SQL, POC validation, UI labels, and email/PDF amounts. Replacing demo accounting values requires ERPNext business configuration and a verified currency policy. Moving beyond one local operator requires durable server-side approvals, proper identity and roles, transaction/idempotency design, audit logging, and deployment controls.
