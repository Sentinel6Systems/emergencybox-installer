/* Shared helpers for the Notes and Calendar pages (the family's board, /api/board/). */
window.BOARD = (() => {
  const {$} = BOX;
  const B = {rev: null};
  B.api = async (method, act, body) => {
    const r = await fetch('/api/board/' + act, {
      method, cache: 'no-store',
      headers: body ? {'Content-Type': 'application/json'} : {},
      body: body ? JSON.stringify(body) : undefined,
    });
    let d = {}; try { d = await r.json(); } catch {}
    if (!r.ok) { const e = new Error(d.error || `The box answered ${r.status}.`); e.status = r.status; throw e; }
    if (d.rev !== undefined) B.rev = d.rev;
    return d;
  };
  // the whole board; null when nothing changed since the last look (unless full)
  B.state = async full => {
    const d = await B.api('GET', 'state' + (!full && B.rev !== null ? '?since=' + B.rev : ''));
    return d.same ? null : d;
  };
  // others' changes show within a few seconds, but never while someone is typing in a dialog
  B.poll = (ok, fn) => setInterval(async () => {
    if (document.hidden || !ok()) return;
    try { const d = await B.state(); if (d) fn(d); } catch {}
  }, 6000);
  let toastT;
  B.toast = (msg, err) => {
    document.querySelectorAll('.toast').forEach(t => t.remove());
    const t = document.createElement('div'); t.className = 'toast' + (err ? ' err' : ''); t.textContent = msg; t.setAttribute('role', 'status');
    document.body.appendChild(t); clearTimeout(toastT); toastT = setTimeout(() => t.remove(), err ? 6000 : 3000);
  };
  B.confirmBox = (title, note, okText) => new Promise(res => {
    $('cfT').textContent = title; $('cfN').textContent = note; $('cfOk').textContent = okText;
    const d = $('cfDlg'); let ok = false;
    $('cfOk').onclick = () => { ok = true; d.close(); };
    d.onclose = () => res(ok); d.showModal();
  });
  B.COLORS = [['', 'No colour'], ['green', 'Green'], ['blue', 'Blue'], ['yellow', 'Yellow'], ['red', 'Red']];
  document.querySelectorAll('dialog').forEach(d => d.addEventListener('click', e => {
    if (e.target === d || e.target.closest('[data-close]')) d.close();
  }));
  return B;
})();
