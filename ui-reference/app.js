const $ = (id) => document.getElementById(id);
const base = [
  ["Amman Textile Supplies", 2401, 7781, 12450, 13975.5, 0],
  ["Petra Trims Co", 2407, 7794, 4820, 5262.25, 0],
  ["Jordan Valley Yarns", 2412, 7810, 23600, 25488, 500],
  ["Aqaba Packaging", 2419, 7822, 3180.75, 3498.825, 0],
  ["Zarqa Dye Works", 2423, 7835, 8940, 9834, 0],
  ["Irbid Label House", 2428, 7841, 1275.5, 1402.25, 0],
  ["Madaba Accessories", 2431, 7856, 6500, 7150, 0],
];
const C = base.map(([name, po, inv, pv, iv, adj]) => ({
  name,
  po: "PO-DEMO-" + po,
  inv: "INV-" + inv,
  id: po,
  pv,
  iv,
  adj,
  net: iv - pv - adj,
  mail: "accounts@" + name.split(" ")[0].toLowerCase() + ".example",
  s: po == 2431 ? "Blocked" : "Ready",
}));
let sel = new Set(),
  busy = false,
  done = {};
try {
  done = JSON.parse(localStorage.getItem("lm3")) || {};
} catch (e) {}
C.forEach((c) => {
  if (done[c.id]) c.s = done[c.id];
});
const jod = (n) =>
  n.toLocaleString("en-US", {
    minimumFractionDigits: 3,
    maximumFractionDigits: 3,
  });
const sum = (a, k = "net") => a.reduce((t, c) => t + c[k], 0);
const wait = (ms) => new Promise((r) => setTimeout(r, ms));
const can = (c) => c.s == "Ready" || c.s == "Draft created";
function save() {
  C.forEach((c) => (done[c.id] = c.s));
  try {
    localStorage.setItem("lm3", JSON.stringify(done));
  } catch (e) {}
}
let filt = "";
let greeted = false,
  line_ = Promise.resolve();
const still = () => matchMedia("(prefers-reduced-motion:reduce)").matches,
  down = () => ($("chat").scrollTop = $("chat").scrollHeight);
function say(t, k) {
  const p = document.createElement("p");
  p.className = k;
  p.textContent = t;
  $("chat").append(p);
  down();
  return p;
}
function reply(t) {
  line_ = line_.then(async () => {
    const p = say("", "");
    if (still()) {
      p.textContent = t;
      return down();
    }
    p.innerHTML = '<span class="dots"><i></i><i></i><i></i></span>';
    down();
    await wait(650);
    p.textContent = "";
    p.classList.add("typing");
    for (const w of t.split(/(?<=\s)/)) {
      p.textContent += w;
      down();
      await wait(32);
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
    const h = new Date().getHours(),
      w = C.filter(can);
    reply(
      `Good ${h < 12 ? "morning" : h < 17 ? "afternoon" : "evening"}, Marshad 👋`,
    );
    reply(
      w.length
        ? `${w.length} invoices are waiting for your approval, worth JOD ${jod(sum(w))}. How can I help?`
        : "Nothing is waiting for your approval. How can I help?",
    );
  }
  down();
}
function draw() {
  const v = C.filter((c) => c.s != "Blocked"),
    open = C.filter(can),
    mail = C.filter((c) => c.s == "Emailed"),
    q = $("q").value.toLowerCase();
  const k = (l, val, sub, p, cls = "") =>
    `<div class="k ${cls}"><span class="mute">${l}</span><b>${val}</b>${p === null ? "" : `<div class="track"><i style="width:${p}%"></i></div>`}<span class="mute">${sub}</span></div>`;
  $("kpi").innerHTML =
    k(
      "Total to recover",
      `JOD ${jod(sum(v))}`,
      `${v.length} verified invoices · not yet received`,
      null,
      "hero",
    ) +
    k(
      "Waiting for approval",
      open.length,
      "JOD " + jod(sum(open)),
      (open.length / C.length) * 100,
    ) +
    k(
      "Suppliers emailed",
      mail.length,
      "JOD " + jod(sum(mail)),
      (mail.length / C.length) * 100,
    ) +
    k(
      "Debit notes created",
      C.filter((c) => c.s == "Draft created" || c.s == "Emailed").length,
      "JOD " +
        jod(sum(C.filter((c) => c.s == "Draft created" || c.s == "Emailed"))),
      (C.filter((c) => c.s == "Draft created" || c.s == "Emailed").length /
        C.length) *
        100,
    );
  $("seg").innerHTML = ["", "Ready", "Draft created", "Emailed", "Blocked"]
    .map(
      (x) =>
        `<button class="${filt == x ? "on" : ""}" onclick="filt='${x}';draw()">${x || "All"} ${C.filter((c) => !x || c.s == x).length}</button>`,
    )
    .join("");
  $("rows").innerHTML =
    C.filter(
      (c) =>
        (!filt || c.s == filt) &&
        (c.name + c.po + c.inv).toLowerCase().includes(q),
    )
      .map(
        (c) =>
          `<tr><td><input type="checkbox" aria-label="Select ${c.name}" ${sel.has(c.id) ? "checked" : ""} ${can(c) ? "" : "disabled"} onchange="this.checked?sel.add(${c.id}):sel.delete(${c.id});draw()"></td><td><button class="who" onclick="info(${c.id})"><span class="av">${c.name[0]}</span><b>${c.name}</b></button></td><td data-l="PO number">${c.po}</td><td data-l="Invoice">${c.inv}</td><td class="n" data-l="PO value">${jod(c.pv)}</td><td class="n" data-l="Invoice value">${jod(c.iv)}</td><td class="n" data-l="To recover"><b>${c.s == "Blocked" ? "Not verified" : jod(c.net)}</b></td><td><span class="pill" style="color:var(${c.s == "Blocked" ? "--bad" : c.s == "Ready" ? "--warn" : "--teal"})">${c.s}</span></td><td><button onclick="${can(c) ? `confirm_(false,${c.id})` : `info(${c.id})`}">${can(c) ? "Process" : "View"}</button></td></tr>`,
      )
      .join("") ||
    '<tr><td colspan="9">No matching invoices. Clear the search or choose All.</td></tr>';
  $("every").textContent = `Process all (${open.length})`;
  $("every").disabled = busy || !open.length;
  $("ref").disabled = busy;
  $("dock").hidden = !sel.size || busy;
  $("fab").style.bottom = sel.size ? "" : "20px";
  $("count").textContent =
    `${sel.size} selected · JOD ${jod(sum(C.filter((c) => sel.has(c.id))))}`;
  $("all").checked = sel.size > 0 && sel.size == open.length;
}
function pickAll(on) {
  sel = new Set(on ? C.filter(can).map((c) => c.id) : []);
  draw();
}
const sheet = (head, body, foot) =>
  `<div class="sh">${head}</div><div class="sb">${body}</div><div class="sf bar">${foot}</div>`;
function show(head, body, btn = "") {
  $("d").innerHTML = sheet(
    head,
    body,
    `<button onclick="$('d').close()">Close</button>${btn}`,
  );
  $("d").showModal();
}
const line = (a, b) =>
  `<div class="line"><span>${a}</span><span class="n">${b}</span></div>`;
function info(id) {
  const c = C.find((c) => c.id == id),
    b = c.s == "Blocked";
  show(
    `<h2>${c.name}</h2><span class="mute">${c.po} · ${c.inv} · ${c.s}</span>`,
    line("Invoice value", "JOD " + jod(c.iv)) +
      line("Less PO value", "JOD " + jod(c.pv)) +
      line("Less previous debit notes", b ? "Unknown" : "JOD " + jod(c.adj)) +
      line(
        "<b>To recover</b>",
        b ? "Not verified" : "<b>JOD " + jod(c.net) + "</b>",
      ) +
      line("Supplier email", c.mail) +
      (b
        ? '<p style="margin-top:14px">The ERP check failed, so this case cannot be processed.</p>'
        : ""),
  );
}
let queue = [];
function confirm_(every, id) {
  queue = C.filter(
    (c) => can(c) && (every || (id ? c.id == id : sel.has(c.id))),
  );
  if (!queue.length) return;
  show(
    `<span class="mute">Review ${queue.length} debit note(s)</span><h1>JOD ${jod(sum(queue))}</h1>`,
    queue
      .map((c) =>
        line(
          `<span><b>${c.name}</b><br><span class="mute">${c.po} · ${c.inv}<br>${c.mail}</span></span>`,
          "<b>JOD " + jod(c.net) + "</b>",
        ),
      )
      .join("") +
      '<p style="margin:14px 0">Submitting posts to ERP and emails each supplier. It cannot be undone here.</p>',
    `<button onclick="run(false)">Drafts only</button><button class="p" onclick="run(true)">Submit and email</button>`,
  );
}
async function run(full) {
  if (busy) return;
  busy = true;
  const list = queue.filter(can),
    steps = full
      ? [
          "Verifying",
          "Creating debit note",
          "Submitting to ERP",
          "Emailing supplier",
        ]
      : ["Verifying", "Creating draft"];
  draw();
  const tick =
    '<svg viewBox="0 0 52 52" aria-hidden="true"><circle cx="26" cy="26" r="23"/><path d="M15 27l8 8 15-17"/></svg>';
  $("d").innerHTML = sheet(
    `<div class="bar"><div class="ring" id="ring">${tick}</div><div class="grow"><h2 id="head" aria-live="polite">Processing…</h2><span class="mute" id="sub">0 of ${list.length} done</span></div></div>`,
    list
      .map(
        (c) =>
          `<div class="job" id="j${c.id}"><div class="mark">${tick}</div><div class="grow"><b>${c.name}</b><div class="mute">Waiting</div></div><b>JOD ${jod(c.net)}</b></div>`,
      )
      .join(""),
    `<button class="p" id="fin" disabled onclick="$('d').close()">Done</button>`,
  );
  let n = 0,
    done = 0;
  for (const c of list) {
    const row = $("j" + c.id),
      note = row.querySelector(".mute");
    row.classList.add("now");
    row.scrollIntoView({ block: "nearest" });
    for (const t of steps) {
      note.textContent = t + "…";
      await wait(380);
      $("ring").style.setProperty(
        "--p",
        (++n / (list.length * steps.length)) * 100,
      );
    }
    c.s = full ? "Emailed" : "Draft created";
    save();
    sel.delete(c.id);
    row.classList.replace("now", "ok");
    note.textContent = full
      ? "Submitted and supplier emailed"
      : "Draft created";
    $("sub").textContent = `${++done} of ${list.length} done`;
    draw();
  }
  busy = false;
  draw();
  $("ring").classList.add("ok");
  $("fin").disabled = false;
  $("head").textContent = full
    ? "All submitted and emailed"
    : "All drafts created";
  $("sub").textContent =
    `${list.length} invoice(s) · JOD ${jod(sum(list))} · Demo, nothing was actually sent`;
}
function countUp(hold) {
  if (matchMedia("(prefers-reduced-motion:reduce)").matches) return;
  document.querySelectorAll(".k b").forEach((el) => {
    const t = el.textContent,
      m = t.match(/\d[\d,]*(\.\d+)?/);
    if (!m) return;
    const end = +m[0].replace(/,/g, ""),
      d = m[1] ? m[1].length - 1 : 0,
      put = (v) =>
        (el.textContent = t.replace(
          m[0],
          v.toLocaleString("en-US", {
            minimumFractionDigits: d,
            maximumFractionDigits: d,
          }),
        ));
    put(0);
    if (hold) return;
    const t0 = performance.now();
    requestAnimationFrame(function step(now) {
      const p = Math.min(1, Math.max(0, (now - t0) / 1400));
      put(end * (1 - Math.pow(1 - p, 3)));
      if (p < 1) requestAnimationFrame(step);
    });
  });
}
async function scan() {
  if (busy) return;
  busy = true;
  draw();
  countUp(true);
  $("checked").textContent = "Checking invoices against purchase orders…";
  $("rows").innerHTML =
    '<tr><td colspan="9"><div class="sk"></div></td></tr>'.repeat(5);
  await wait(1100);
  busy = false;
  draw();
  countUp();
  $("checked").textContent =
    `${C.length} overbilled invoices found · Last checked ${new Date().toLocaleTimeString()}`;
}
function reset() {
  if (busy) return;
  try {
    localStorage.removeItem("lm3");
  } catch (e) {}
  done = {};
  sel.clear();
  C.forEach((c) => (c.s = c.id == 2431 ? "Blocked" : "Ready"));
  draw();
  scan();
}
function resetDemo() {
  if (busy) return;
  filt = "";
  $("q").value = "";
  reset();
  $("chat").innerHTML =
    "<p>Demo reset. No debit notes are created and no emails are marked as sent.</p>";
}
function ask(t) {
  if (!t.trim()) return;
  if (/^\s*(reset|resret)( demo)?\s*$/i.test(t)) return resetDemo();
  const q = t.toLowerCase(),
    v = C.filter((c) => c.s != "Blocked");
  const desc = (c) =>
    `${c.name}, ${c.po}, ${c.inv}: invoice JOD ${jod(c.iv)}, PO JOD ${jod(c.pv)}, ${c.s == "Blocked" ? "not verified" : "to recover JOD " + jod(c.net)}. Status: ${c.s}.`;
  const hit = C.filter(
    (c) =>
      [c.po, c.inv, c.name.split(" ")[0]].some((k) =>
        q.includes(k.toLowerCase()),
      ) || q.includes(c.name.toLowerCase()),
  );
  const r = hit.length
    ? hit.map(desc).join("\n")
    : /larg|high|biggest/.test(q)
      ? desc([...v].sort((a, b) => b.net - a.net)[0])
      : /block|fail/.test(q)
        ? C.filter((c) => c.s == "Blocked")
            .map(desc)
            .join("\n")
        : /total|recover|amount/.test(q)
          ? `JOD ${jod(sum(v))} to recover across ${v.length} verified cases. This is not money received yet.`
          : /calc|how/.test(q)
            ? "To recover = invoice value − PO value − previous debit notes."
            : /email|sent|pending|ready|status|list|case/.test(q)
              ? C.map((c) => `${c.name}: ${c.s}`).join("\n")
              : "I can’t answer that reliably from the case data.";
  say(t, "me");
  reply(r);
}
$("d").addEventListener("cancel", (e) => {
  if (busy) e.preventDefault();
});
draw();
scan();
document.addEventListener("pointerdown", (e) => {
  if (!$("ai").hidden && !$("ai").contains(e.target)) ai(false);
});
document.querySelector(".top svg").addEventListener("dblclick", reset);
document.addEventListener("keydown", (e) => {
  if (e.key == "Escape" && !$("ai").hidden) ai(false);
});
const d_ = $("d"),
  open_ = d_.showModal.bind(d_),
  close_ = d_.close.bind(d_),
  ai_ = ai,
  OUT = "cubic-bezier(.16,1,.3,1)";
const hidden = { opacity: 0, transform: "translateY(20px) scale(.96)" },
  shown_ = { opacity: 1, transform: "none" };
let closing = false;
d_.showModal = () => {
  if (d_.open) return;
  open_();
  if (!still()) d_.animate([hidden, shown_], { duration: 380, easing: OUT });
};
const leave = (el, done) => {
  const a = el.animate([shown_, hidden], {
    duration: 180,
    easing: "ease-in",
    fill: "forwards",
  });
  a.onfinish = () => {
    done();
    a.cancel();
  };
};
d_.close = () => {
  if (still()) return close_();
  if (closing || !d_.open) return;
  closing = true;
  leave(d_, () => {
    close_();
    closing = false;
  });
};
d_.addEventListener("cancel", (e) => {
  e.preventDefault();
  if (!busy) d_.close();
});
ai = (on) => {
  const a = $("ai");
  if (still()) return ai_(on);
  if (on) {
    ai_(true);
    a.animate([hidden, shown_], { duration: 380, easing: OUT });
  } else if (!a.hidden) leave(a, () => ai_(false));
};
