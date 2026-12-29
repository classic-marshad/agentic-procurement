'use strict';
// Display-only effects. Reads rendered text; never calls APIs or changes app state.
(() => {
  const kpi = document.getElementById('kpi'), rows = document.getElementById('rows');
  const still = matchMedia('(prefers-reduced-motion: reduce)').matches;
  const last = [];
  let signature = '', started = 0;
  new MutationObserver(() => {
    if (!started) started = performance.now();
    else if (performance.now() - started > 900) kpi.classList.add('seen');
    kpi.querySelectorAll('.k b').forEach((el, i) => {
      const final = el.textContent, m = /^(JOD )?([\d,]+)(\.\d\d)?$/.exec(final);
      if (!m) return;
      const to = Number((m[2] + (m[3] || '')).replace(/,/g, ''));
      const from = last[i] ?? 0;
      last[i] = to;
      if (still || from === to) return;
      if (i === 0) {
        kpi.classList.remove('counted'); void kpi.offsetWidth; kpi.classList.add('counted');
      }
      const begin = performance.now(), digits = m[3] ? 2 : 0;
      const step = now => {
        const t = Math.min(1, (now - begin) / 900);
        if (t === 1) { el.textContent = final; return; }
        const value = from + (to - from) * (1 - Math.pow(1 - t, 3));
        el.textContent = (m[1] || '') + value.toLocaleString('en-US',
          {minimumFractionDigits: digits, maximumFractionDigits: digits});
        requestAnimationFrame(step);
      };
      requestAnimationFrame(step);
    });
  }).observe(kpi, {childList: true});
  // Assistant replies: thinking dots, then one word at a time.
  const chat = document.getElementById('chat');
  let queue = Promise.resolve();
  const wait = ms => new Promise(done => setTimeout(done, ms));
  new MutationObserver(changes => {
    if (still) return;
    changes.forEach(change => change.addedNodes.forEach(p => {
      if (p.nodeName !== 'P' || p.className === 'me') return;
      const words = p.textContent.split(/(\s+)/);
      p.hidden = true;
      queue = queue.then(async () => {
        p.hidden = false;
        p.innerHTML = '<span class="dots"><i></i><i></i><i></i></span>';
        chat.scrollTop = chat.scrollHeight;
        await wait(700);
        p.textContent = '';
        p.classList.add('typing');
        for (const word of words) {
          p.textContent += word;
          chat.scrollTop = chat.scrollHeight;
          if (word.trim()) await wait(55);
        }
        p.classList.remove('typing');
      });
    }));
  }).observe(chat, {childList: true});
  // Animate rows only when the records change, not on every re-render.
  new MutationObserver(() => {
    const next = rows.textContent;
    rows.classList.toggle('enter', next !== signature);
    signature = next;
  }).observe(rows, {childList: true});
})();
