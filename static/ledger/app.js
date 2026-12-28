const $ = (id) => document.getElementById(id);
const esc = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
const jod = (value) =>
  Number(value || 0).toLocaleString("en-US", {
    minimumFractionDigits: 3,
    maximumFractionDigits: 3,
  });
let cases = [],
  chosen = new Set(),
  filter = "",
  page = 0,
  csrf = "",
  busy = false,
  activeRunId = null,
  processingEnabled = false;
let scanPoll = null,
  pollBusy = false;
let scanLimited = false,
  greeted = false,
  replyQueue = Promise.resolve();
const size = 20;
const eligible = (c) => c.status === "Ready";
const current = () =>
  cases.filter(
    (c) =>
      (!filter || c.status === filter) &&
      `${c.supplier} ${c.po} ${c.invoice} ${c.draft_ref}`
        .toLowerCase()
        .includes($("q").value.toLowerCase()),
  );
const slice = () => current().slice(page * size, (page + 1) * size);
const sum = (list) =>
  list.reduce((total, c) => total + Number(c.net_jod || 0), 0);
function notice(message) {
  $("notice").textContent = message;
  $("notice").hidden = !message;
}
async function api(path, method = "GET", data = null) {
  const response = await fetch(`/ledger${path}`, {
    method,
    credentials: "same-origin",
    headers: {
      ...(method !== "GET"
        ? { "Content-Type": "application/json", "X-Ledger-CSRF": csrf }
        : {}),
    },
    body: method === "GET" ? undefined : JSON.stringify(data || {}),
  });
  const value = await response.json().catch(() => ({}));
  if (!response.ok)
    throw new Error(value.error || `Request failed (HTTP ${response.status})`);
  return value;
}
function card(title, value, subtitle, hero = false, progress = null) {
  const track =
    progress === null
      ? ""
      : `<div class="track"><i style="width:${Math.max(0, Math.min(100, progress))}%"></i></div>`;
  return `<div class="k ${hero ? "hero" : ""}"><span class="mute">${esc(title)}</span><b>${esc(value)}</b>${track}<span class="mute">${esc(subtitle)}</span></div>`;
}
function render() {
  const verified = cases.filter((c) => c.status === "Ready" || c.docstatus === 1);
  const candidates = cases.filter((c) => Number(c.net_jod) > 0);
  const ready = cases.filter((c) => c.status === "Ready"),
    submitted = cases.filter((c) => c.docstatus === 1),
    sent = cases.filter((c) => c.email_status === "accepted");
  $("kpi").innerHTML =
    card(
      "Net Potential Recovery",
      `JOD ${jod(sum(candidates))}`,
      `${candidates.length} Databricks candidates · ${verified.length} verified for processing · not cash recovered`,
      true,
    ) +
    card(
      "Ready to Process",
      ready.length,
      `JOD ${jod(sum(ready))}`,
      false,
      (100 * ready.length) / (cases.length || 1),
    ) +
    card(
      "Emails Sent",
      sent.length,
      "Provider accepted; delivery unconfirmed",
      false,
      (100 * sent.length) / (cases.length || 1),
    ) +
    card(
      "Debit Notes Submitted",
      submitted.length,
      "Posted ERPNext adjustments; not cash recovered",
      false,
      (100 * submitted.length) / (cases.length || 1),
    );
  $("seg").innerHTML = [
    "",
    "Investigating",
    "Candidate",
    "Ready",
    "Processing",
    "Completed",
    "Failed",
    "Blocked",
    "Unconfirmed",
  ]
    .map(
      (status) =>
        `<button type="button" data-filter="${esc(status)}" class="${status === filter ? "on" : ""}">${esc(status || "All")} ${cases.filter((c) => !status || c.status === status).length}</button>`,
    )
    .join("");
  const matches = current();
  if (page * size >= matches.length && page)
    page = Math.max(0, Math.ceil(matches.length / size) - 1);
  $("rows").innerHTML =
    slice()
      .map(
        (
          c,
          i,
        ) => `<tr><td><input type="checkbox" data-pick="${i}" aria-label="Select ${esc(c.supplier)}" ${chosen.has(c.id) ? "checked" : ""} ${eligible(c) ? "" : "disabled"}></td>
    <td><button class="who" data-info="${i}"><span class="av">${esc(c.supplier?.[0] || "?")}</span><b>${esc(c.supplier)}</b></button></td>
    <td data-l="PO number">${esc(c.po)}</td><td data-l="Invoice">${esc(c.invoice || "Unverified")}</td>
    <td class="n" data-l="PO value">${jod(c.po_value_jod)}</td><td class="n" data-l="Invoice value">${jod(c.invoice_value_jod)}</td>
    <td class="n" data-l="Net potential recovery"><b>${jod(c.net_jod)}</b></td>
    <td><span class="pill" style="color:var(${["Blocked", "Unconfirmed", "Failed"].includes(c.status) ? "--bad" : c.status === "Ready" ? "--warn" : "--teal"})">${esc(c.status)}</span></td>
    <td><button data-info="${i}">${["Blocked", "Candidate"].includes(c.status) ? "View Reason" : "View"}</button>${c.status === "Ready" ? ` <button data-process="${i}" ${processingEnabled ? "" : "disabled"}>Process</button>` : ""}${c.status === "Failed" && ["draft_verification", "submission", "pdf", "email_request"].includes(c.stage) ? ` <button data-retry="${i}" ${processingEnabled ? "" : "disabled"}>Retry</button>` : ""}</td></tr>`,
      )
      .join("") || '<tr><td colspan="9">No matching cases.</td></tr>';
  $("page-info").textContent =
    `${matches.length ? page * size + 1 : 0}–${Math.min((page + 1) * size, matches.length)} of ${matches.length} scanned matches`;
  $("prev").disabled = page === 0;
  $("next").disabled = (page + 1) * size >= matches.length;
  const onPage = slice().filter(eligible);
  $("all").checked = !!onPage.length && onPage.every((c) => chosen.has(c.id));
  $("all").indeterminate =
    onPage.some((c) => chosen.has(c.id)) && !$("all").checked;
  const selected = cases.filter((c) => chosen.has(c.id) && eligible(c));
  $("dock").hidden = !selected.length || busy;
  $("fab").style.bottom =
    selected.length && !busy
      ? ""
      : "calc(20px + env(safe-area-inset-bottom, 0px))";
  $("count").textContent =
    `${selected.length} selected · JOD ${jod(sum(selected))}`;
  $("draft-selected").disabled = busy || !processingEnabled || !selected.length;
  $("draft-selected").textContent = `Process Selected (${selected.length})`;
  $("process-selected").disabled = busy || !processingEnabled || !selected.length;
  $("process-selected").textContent = `Process Selected (${selected.length})`;
  $("every").disabled = busy || !processingEnabled || !matches.some(eligible);
  $("every").textContent =
    `Process All (${matches.filter(eligible).length} matching)`;
  $("ref").disabled = busy;
}
function show(title, body, footer = "") {
  $("d").innerHTML =
    `<div class="sh"><h2>${title}</h2></div><div class="sb">${body}</div><div class="sf bar"><button type="button" id="modal-close">Close</button>${footer}</div>`;
  $("modal-close").onclick = () => $("d").close();
  $("d").showModal();
}
function line(label, value) {
  return `<div class="line"><span>${esc(label)}</span><span class="n">${esc(value)}</span></div>`;
}
async function details(c) {
  show(
    esc(c.supplier),
    `<p class="mute">${esc(c.po)} · ${esc(c.invoice || "Invoice unverified")} · ${esc(c.status)}</p>` +
      line("PO value (JOD)", jod(c.po_value_jod)) +
      line("Invoice value (JOD)", jod(c.invoice_value_jod)) +
      line("AP overbilling (JOD)", jod(c.gross_jod)) +
      line("Existing adjustments (JOD)", jod(c.adjusted_jod)) +
      line(
        "Net Potential Recovery (JOD)",
        jod(c.net_jod),
      ) +
      line(
        "Article / GRN",
        `${c.article || "Unverified"} / ${c.grn || "Unverified"}`,
      ) +
      line("Quantity", c.quantity || "Unverified") +
      line(
        `PO / invoice unit rates (${c.source_currency || "currency unverified"})`,
        `${c.po_unit_rate || "Unverified"} / ${c.invoice_unit_rate || "Unverified"}`,
      ) +
      line("ERPNext debit note", c.draft_ref || "None") +
      line("Submission", c.docstatus === 1 ? "Submitted" : c.docstatus === 0 ? "Draft" : "Not submitted") +
      line("Current stage", c.stage || "Investigation") +
      line("Test email", c.email_status === "accepted" ? "Provider accepted; inbox delivery unconfirmed" : c.email_status || "Not sent") +
      (c.docstatus === 1 && ["Completed", "Failed", "Unconfirmed"].includes(c.status) ?
        `<p><a href="/ledger/attachment/${encodeURIComponent(c.id)}" target="_blank" rel="noopener">View submitted debit note PDF</a></p>` : "") +
      (c.reason ? `<p class="notice">${esc(c.reason)}</p>` : "") +
      `<p class="muted-small">Processing submits an ERPNext adjustment and sends a PDF only to the configured internal test mailbox. This does not establish cash recovery.</p>`,
    c.status === "Ready"
      ? `<button class="p" id="modal-action" ${processingEnabled ? "" : "disabled"}>Process</button>`
      : c.status === "Failed" && ["draft_verification", "submission", "pdf", "email_request"].includes(c.stage)
        ? `<button class="p" id="modal-action" ${processingEnabled ? "" : "disabled"}>Retry</button>`
        : "",
  );
  if ($("modal-action"))
    $("modal-action").onclick = () => {
      $("d").close();
      processCases([c], c.status === "Failed");
    };
  try {
    const history = await api(`/history/${encodeURIComponent(c.id)}`);
    if ($("d").open && history.events.length) {
      const p = document.createElement("p");
      p.className = "muted-small";
      p.textContent =
        "History: " +
        history.events
          .map(
            (event) =>
              `${event.status}${event.detail ? ` — ${event.detail}` : ""} (${new Date(event.created).toLocaleString()})`,
          )
          .join(" · ");
      $("d").querySelector(".sb").append(p);
    }
  } catch (_) {}
}
async function load(scan = false) {
  busy = true;
  render();
  $("checked").textContent = scan ? "Investigating cases…" : "Loading cases…";
  try {
    const result = await api(scan ? "/scan" : "/cases", scan ? "POST" : "GET");
    if (scan) scanLimited = !!result.scan_limited;
    processingEnabled = result.processing_enabled ?? processingEnabled;
    cases = result.cases;
    chosen = new Set(
      [...chosen].filter((id) => cases.some((c) => c.id === id && eligible(c))),
    );
    $("checked").textContent = result.in_progress
      ? `Reconciling ${cases.length} Databricks candidates…`
      : `Last updated ${new Date().toLocaleString()} · ${cases.length} investigated cases${scanLimited ? " · top 20 scan" : ""}`;
    notice(result.exceptions ? `${result.exceptions} source records could not be investigated.` :
      !processingEnabled ? "Automated processing is disabled for this local POC." : "");
    if (result.in_progress) startPolling();
    const active = cases.find(c => c.status === "Processing" && c.run_id);
    if (active && !activeRunId) {
      busy = true;
      show("Processing cases", "<p>Resuming recorded run progress…</p>");
      pollRun(active.run_id);
    }
  } catch (e) {
    notice(e.message);
    $("checked").textContent = "Source scan unavailable";
  } finally {
    busy = !!activeRunId;
    render();
  }
}
function startPolling() {
  if (scanPoll) return;
  scanPoll = setInterval(async () => {
    if (pollBusy) return;
    pollBusy = true;
    try {
      const result = await api("/cases");
      cases = result.cases;
      processingEnabled = result.processing_enabled ?? processingEnabled;
      chosen = new Set(
        [...chosen].filter((id) =>
          cases.some((c) => c.id === id && eligible(c)),
        ),
      );
      const pending = cases.filter((c) => c.status === "Investigating").length;
      $("checked").textContent = result.in_progress
        ? `Reconciling ${pending} of ${cases.length} cases…`
        : `Last updated ${new Date().toLocaleString()} · ${cases.length} investigated cases${scanLimited ? " · top 20 scan" : ""}`;
      render();
      if (!result.in_progress) {
        clearInterval(scanPoll);
        scanPoll = null;
      }
    } catch (e) {
      notice(e.message);
      clearInterval(scanPoll);
      scanPoll = null;
    } finally {
      pollBusy = false;
    }
  }, 2500);
}
let runPollTimer = null, runPollBusy = false;
function runView(run) {
  if (!$('d').open) return;
  $('d').querySelector('.sh h2').textContent = run.state === 'Processing' ? 'Processing cases' : 'Processing outcomes';
  $('d').querySelector('.sb').innerHTML = run.cases.map(item =>
    `<div class="job"><div class="grow"><b>${esc(item.case_id)}</b><div class="mute">${esc(item.stage)} · ${esc(item.status)}${item.error ? ': ' + esc(item.error) : ''}</div></div></div>`
  ).join('');
}
async function pollRun(runId) {
  if (runPollTimer) clearInterval(runPollTimer);
  activeRunId = runId;
  const poll = async () => {
    if (runPollBusy) return;
    runPollBusy = true;
    try {
      const run = await api(`/runs/${encodeURIComponent(runId)}`);
      runView(run);
      const currentCases = await api('/cases');
      cases = currentCases.cases;
      render();
      if (run.state !== 'Processing') {
        clearInterval(runPollTimer); runPollTimer = null; activeRunId = null; busy = false;
        chosen.clear(); render();
        const counts = run.cases.reduce((map, item) =>
          ((map[item.status] = (map[item.status] || 0) + 1), map), {});
        notice('Run finished · ' + Object.entries(counts).map(([name, count]) => `${name}: ${count}`).join(' · '));
        if ($('d').open) {
          $('d').querySelector('.sf').innerHTML = '<button id="done">Done</button>';
          $('done').onclick = () => $('d').close();
        }
      }
    } catch (error) {
      clearInterval(runPollTimer); runPollTimer = null; busy = false; render(); notice(error.message);
    } finally { runPollBusy = false; }
  };
  await poll();
  if (activeRunId === runId) runPollTimer = setInterval(poll, 1200);
}
async function processCases(selected, retry=false) {
  if (busy || !processingEnabled || !selected.length) return;
  busy = true; render();
  try {
    const facts = selected.map(c => ({id:c.id, net_jod:c.net_jod, updated:c.updated}));
    const result = await api('/runs', 'POST', {cases:facts, retry});
    show('Processing cases', `<p class="muted-small">This action submits verified ERPNext debit notes and sends their PDFs to the internal test mailbox.</p>` +
      selected.map(c => `<div class="job"><div class="grow"><b>${esc(c.po)}</b><div class="mute">Validation queued</div></div></div>`).join(''));
    pollRun(result.run_id);
  } catch (error) { busy = false; render(); notice(error.message); }
}
function say(message, kind = "") {
  const p = document.createElement("p");
  p.className = kind;
  p.textContent = message;
  $("chat").append(p);
  $("chat").scrollTop = $("chat").scrollHeight;
  return p;
}
function reply(message) {
  replyQueue = replyQueue.then(async () => {
    const p = say("");
    if (matchMedia("(prefers-reduced-motion: reduce)").matches) {
      p.textContent = message;
      return;
    }
    p.innerHTML = '<span class="dots"><i></i><i></i><i></i></span>';
    await new Promise((resolve) => setTimeout(resolve, 400));
    p.textContent = "";
    p.classList.add("typing");
    for (const word of message.split(/(?<=\s)/)) {
      p.textContent += word;
      $("chat").scrollTop = $("chat").scrollHeight;
      await new Promise((resolve) => setTimeout(resolve, 20));
    }
    p.classList.remove("typing");
  });
}
function ai(on) {
  $("ai").hidden = !on;
  $("fab").hidden = on;
  if (!on) return;
  $("box").focus();
  if (!greeted) {
    greeted = true;
    const hour = new Date().getHours();
    const ready = cases.filter((c) => c.status === "Ready");
    reply(
      `Good ${hour < 12 ? "morning" : hour < 17 ? "afternoon" : "evening"}, Marshad 👋`,
    );
    reply(
      ready.length
        ? `${ready.length} cases are ready to process, worth JOD ${jod(sum(ready))}. How can I help?`
        : "No cases are ready to process yet. How can I help?",
    );
  }
  $("chat").scrollTop = $("chat").scrollHeight;
}
async function ask(question) {
  if (!question.trim()) return;
  say(question, "me");
  const answer = say("Checking investigated cases…");
  try {
    answer.textContent = (await api("/assistant", "POST", { question })).answer;
  } catch (e) {
    answer.textContent = e.message;
  }
  $("chat").scrollTop = $("chat").scrollHeight;
}
$("seg").onclick = (e) => {
  const button = e.target.closest("[data-filter]");
  if (button) {
    filter = button.dataset.filter;
    page = 0;
    chosen.clear();
    render();
  }
};
$("rows").onchange = (e) => {
  const box = e.target.closest("[data-pick]");
  if (box) {
    const c = slice()[Number(box.dataset.pick)];
    box.checked ? chosen.add(c.id) : chosen.delete(c.id);
    render();
  }
};
$("rows").onclick = (e) => {
  const process = e.target.closest("[data-process]");
  if (process) return processCases([slice()[Number(process.dataset.process)]]);
  const retry = e.target.closest("[data-retry]");
  if (retry) return processCases([slice()[Number(retry.dataset.retry)]], true);
  const button = e.target.closest("[data-info]");
  if (button) details(slice()[Number(button.dataset.info)]);
};
$("all").onchange = (e) => {
  for (const c of slice().filter(eligible))
    e.target.checked ? chosen.add(c.id) : chosen.delete(c.id);
  render();
};
$("match").onclick = () => {
  for (const c of current().filter(eligible)) chosen.add(c.id);
  render();
};
$("clear").onclick = () => {
  chosen.clear();
  render();
};
$("q").oninput = () => {
  page = 0;
  chosen.clear();
  render();
};
$("prev").onclick = () => {
  page--;
  render();
};
$("next").onclick = () => {
  page++;
  render();
};
$("ref").onclick = () => load(true);
$("every").onclick = () => processCases(current().filter(eligible));
$("process-selected").onclick = () => processCases(cases.filter(c => chosen.has(c.id) && eligible(c)));
$("draft-selected").onclick = $("process-selected").onclick;
$("fab").onclick = () => ai(true);
$("close-ai").onclick = () => ai(false);
$("expand").onclick = () => $("ai").classList.toggle("wide");
$("ask-form").onsubmit = (e) => {
  e.preventDefault();
  ask($("box").value);
  $("box").value = "";
};
document
  .querySelectorAll("[data-question]")
  .forEach((button) => (button.onclick = () => ask(button.dataset.question)));
render();
fetch("/ledger/session", { credentials: "same-origin" })
  .then(async (response) => {
    if (!response.ok)
      throw Error(`Session initialization failed (HTTP ${response.status})`);
    const session = await response.json();
    csrf = session.csrf;
    processingEnabled = !!session.processing_enabled;
    await load(true);
  })
  .catch((error) => {
    notice(error.message);
    $("checked").textContent = "Local session unavailable";
  });
