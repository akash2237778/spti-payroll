
/* Labels written next to their field (<label>Name</label><input>) are tied to it: clicking the label focuses the field
   and screen readers announce the field by its label. */
(function () {
  var n = 0, CTRL = 'input:not([type=hidden]), select, textarea';
  function ctrl(el) {
    if (!el || el.tagName === 'LABEL') return null;
    if (el.matches(CTRL)) return el;
    var c = el.querySelectorAll(CTRL);
    return c.length === 1 ? c[0] : null;
  }
  document.querySelectorAll('label:not([for])').forEach(function (l) {
    if (l.querySelector(CTRL)) return;
    var c = ctrl(l.nextElementSibling);
    if (!c || (c.id && document.querySelector('label[for="' + c.id + '"]'))) return;
    if (!c.id) c.id = 'fld-' + (++n);
    l.htmlFor = c.id;
  });
})();

/* Quick find above long lists: <table data-find="what to type">. Type part of a name, ID, status ...; Esc clears;
   "/" jumps to the box. The text is kept while moving between months / pages of the same kind. */
(function () {
  document.querySelectorAll('table[data-find]').forEach(function (t, ti) {
    var rows = Array.prototype.filter.call(t.rows, function (r) { return r.querySelector('td') && !r.hidden && !r.classList.contains('grp-head'); });
    if (rows.length < 8) return;
    rows.forEach(function (r) { r.dataset.tf = (r.innerText || r.textContent).toLowerCase().replace(/\s+/g, ' '); });
    var heads = Array.prototype.filter.call(t.rows, function (r) { return r.classList.contains('grp-head'); });
    var box = document.createElement('div'); box.className = 'tfind noprint';
    box.innerHTML = '<input type="search" placeholder="Find: ' + t.dataset.find + '" aria-label="Find in this list"><span class="count"></span>';
    var anchor = t.closest('.scroll') || t; anchor.parentNode.insertBefore(box, anchor);
    var inp = box.querySelector('input'), cnt = box.querySelector('.count'), key = 'spti-find:' + location.pathname + ':' + ti;
    function run() {
      var q = inp.value.trim().toLowerCase(), words = q ? q.split(/\s+/) : [], shown = 0;
      rows.forEach(function (r) {
        var ok = words.every(function (w) { return r.dataset.tf.indexOf(w) !== -1; });
        r.classList.toggle('tf-hide', !ok); if (ok) shown++;
      });
      heads.forEach(function (h) { h.classList.toggle('tf-hide', !!q); });
      cnt.textContent = q ? shown + ' of ' + rows.length : '';
      try { sessionStorage.setItem(key, inp.value); } catch (e) {}
    }
    inp.addEventListener('input', run);
    inp.addEventListener('keydown', function (e) { if (e.key === 'Escape') { inp.value = ''; run(); } });
    try { var v = sessionStorage.getItem(key); if (v) { inp.value = v; run(); } } catch (e) {}
  });
  document.addEventListener('keydown', function (e) {
    if (e.key !== '/' || /INPUT|SELECT|TEXTAREA/.test((document.activeElement || {}).tagName || '')) return;
    var i = document.querySelector('.tfind input'); if (i) { e.preventDefault(); i.focus(); i.select(); }
  });
})();


/* Red (danger) buttons and buttons with data-confirm ask first, unless their form already asks (onsubmit). */
document.addEventListener('submit', function (e) {
  var b = e.submitter, f = e.target;
  if (!b || f.hasAttribute('onsubmit') || b.hasAttribute('onclick')) return;
  if (!(b.classList.contains('danger') || b.dataset.confirm)) return;
  var what = b.dataset.confirm || ((b.textContent || '').trim() + ' - are you sure?');
  if (!confirm(what)) { e.preventDefault(); e.stopImmediatePropagation(); }
}, true);


/* After saving: keep the reader's place (page + scrolling tables) and show which button did the saving -
   it is greyed out with a tick until something in its form changes. While saving the button shows "Saving...". */
(function () {
  var KEY = 'spti-scroll';
  function boxes() { return Array.prototype.slice.call(document.querySelectorAll('.scroll, .roster-wrap')); }
  function sig(f) {   // identifies "the same form" after the page reloads: action + its hidden identity fields
    var parts = [f.getAttribute('action') || location.pathname];
    Array.prototype.forEach.call(f.querySelectorAll('input[type=hidden]'), function (h) {
      if (h.name && h.name !== 'csrf' && h.name !== 'back') parts.push(h.name + '=' + h.value);
    });
    return parts.join('|');
  }
  function label(b) { return (b.textContent || b.value || '').replace(/\s+/g, ' ').trim(); }
  document.addEventListener('submit', function (e) {
    var f = e.target;
    if (e.defaultPrevented || (f.method || '').toLowerCase() !== 'post' || (f.target && f.target !== '_self')) return;
    if (f.dataset.busy) { e.preventDefault(); return; }          // no double submit
    f.dataset.busy = '1';
    var b = e.submitter || f.querySelector('button:not([type=button]), input[type=submit]');
    var same = Array.prototype.filter.call(document.forms, function (x) { return sig(x) === sig(f); });
    try {
      sessionStorage.setItem(KEY, JSON.stringify({ path: location.pathname, x: window.scrollX, y: window.scrollY,
        inner: boxes().map(function (x) { return [x.scrollLeft, x.scrollTop]; }), t: Date.now(),
        form: sig(f), nth: same.indexOf(f), btn: b ? [b.name || '', b.value || '', label(b)] : null }));
    } catch (err) {}
    if (b) setTimeout(function () { b.dataset.label = label(b); b.textContent = 'Saving…'; b.disabled = true; b.classList.add('busy'); }, 0);
  });
  // a page shown again from the browser cache must not keep a button stuck on "Saving..."
  window.addEventListener('pageshow', function (ev) {
    if (!ev.persisted) return;
    document.querySelectorAll('button.busy').forEach(function (b) { b.disabled = false; b.textContent = b.dataset.label; b.classList.remove('busy'); });
    Array.prototype.forEach.call(document.forms, function (f) { delete f.dataset.busy; });
  });
  var saved = null;
  try { saved = JSON.parse(sessionStorage.getItem(KEY) || 'null'); sessionStorage.removeItem(KEY); } catch (err) {}
  if (!saved || saved.path !== location.pathname || Date.now() - saved.t > 30000) return;
  if ('scrollRestoration' in history) history.scrollRestoration = 'manual';
  function restore() {
    boxes().forEach(function (b, i) { var v = saved.inner[i]; if (v) { b.scrollLeft = v[0]; b.scrollTop = v[1]; } });
    window.scrollTo(saved.x, saved.y);
  }
  restore();
  window.addEventListener('load', function () { restore(); requestAnimationFrame(restore); });
  if (location.hash) history.replaceState(null, '', location.pathname + location.search);   // no jump to #section

  // success: grey out the button that saved, until its form is changed
  var ok = document.querySelector('.flashes .flash.ok'), bad = document.querySelector('.flashes .flash.error');
  if (!ok || bad || !saved.btn) return;
  var forms = Array.prototype.filter.call(document.forms, function (x) { return sig(x) === saved.form; });
  var f = forms[saved.nth] || (forms.length === 1 ? forms[0] : null);
  if (!f) return;
  var btn = Array.prototype.find.call(f.elements, function (el) {
    return (el.tagName === 'BUTTON' || el.type === 'submit') && (el.name || '') === saved.btn[0] && (el.value || '') === saved.btn[1] && label(el) === saved.btn[2];
  });
  if (!btn || btn.disabled) return;
  var text = label(btn);
  btn.dataset.label = text;
  btn.textContent = (/^save\b/i.test(text) ? 'Saved' : text) + ' ✓';
  btn.disabled = true; btn.classList.add('done');
  var oldTitle = btn.title; btn.title = 'Saved - change something to enable again';
  function wake() {
    if (!btn.classList.contains('done')) return;
    btn.classList.remove('done'); btn.disabled = false; btn.textContent = btn.dataset.label; btn.title = oldTitle;
  }
  Array.prototype.forEach.call(f.elements, function (el) {
    if (el !== btn) { el.addEventListener('input', wake); el.addEventListener('change', wake); }
  });
})();

/* ---------------------------------------------------------------- notices (flash messages) as toasts */
(function () {
  var box = document.querySelector('.flashes');
  if (!box) return;
  box.querySelectorAll('.flash').forEach(function (f) {
    f.removeAttribute('onclick');
    var x = document.createElement('button'); x.type = 'button'; x.className = 'toast-x'; x.setAttribute('aria-label', 'Close'); x.textContent = '×';
    x.onclick = function () { f.remove(); };
    f.appendChild(x);
    if (f.classList.contains('ok')) setTimeout(function () { f.classList.add('fade'); setTimeout(function () { f.remove(); }, 400); }, 6000);
  });
})();

/* ---------------------------------------------------------------- thin loading bar while the next page loads */
(function () {
  var bar = document.getElementById('navbar-progress');
  if (!bar) return;
  function start() { bar.className = 'go'; }
  document.addEventListener('click', function (e) {
    var a = e.target.closest && e.target.closest('a[href]');
    if (!a || e.defaultPrevented || e.button || e.ctrlKey || e.metaKey || e.shiftKey || a.target || a.hasAttribute('download')) return;
    var h = a.getAttribute('href');
    if (!h || h[0] === '#' || a.origin !== location.origin || /\.(csv|xlsx|pdf)(\?|$)/.test(a.pathname) || a.pathname.indexOf('/export/') === 0) return;
    start();
  });
  document.addEventListener('submit', function (e) { setTimeout(function () { if (!e.defaultPrevented && !e.target.target) start(); }, 0); });
  window.addEventListener('pageshow', function () { bar.className = ''; });
})();

/* ---------------------------------------------------------------- menu groups: click / tap / keyboard */
(function () {
  var groups = document.querySelectorAll('.nav-group');
  function closeAll(except) { groups.forEach(function (g) { if (g !== except) g.classList.remove('open'); }); }
  groups.forEach(function (g) {
    var b = g.querySelector('button');
    b.addEventListener('click', function (e) { e.stopPropagation(); var o = !g.classList.contains('open'); closeAll(g); g.classList.toggle('open', o); b.setAttribute('aria-expanded', o); });
  });
  document.addEventListener('click', function (e) { if (!e.target.closest('.nav-group')) closeAll(); });
  document.addEventListener('keydown', function (e) { if (e.key === 'Escape') closeAll(); });
})();

/* ---------------------------------------------------------------- search box (Ctrl+K): employees, pages, months */
(function () {
  var dlg = document.getElementById('cmdk'), q = document.getElementById('cmdk-q'), list = document.getElementById('cmdk-list');
  if (!dlg) return;
  var emps = null, items = [], sel = 0;
  var MONTHS = ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'];
  var pages = Array.prototype.map.call(document.querySelectorAll('.mainnav a[href]'), function (a) {
    var b = a.querySelector('b'); return { label: (b ? b.textContent : a.textContent).replace(/\d+$/, '').trim(), href: a.getAttribute('href'), kind: 'Page' };
  }).filter(function (p) { return p.label && p.label !== 'Sign out'; });
  function curMonth() {
    var m = new URLSearchParams(location.search).get('month'); if (m) return m;
    var d = new Date(); return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0');
  }
  function open() {
    dlg.hidden = false; q.value = ''; q.focus(); render();
    if (!emps) fetch('/api/emp-index', { credentials: 'same-origin' }).then(function (r) { return r.json(); })
      .then(function (d) { emps = d; render(); }).catch(function () { emps = []; });
  }
  function close() { dlg.hidden = true; }
  function esc(t) { return String(t).replace(/[&<>"]/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]; }); }
  function render() {
    var t = q.value.trim().toLowerCase(), words = t ? t.split(/\s+/) : [], out = [];
    var mm = t.match(/^([a-z]{3})[a-z]*\s*(\d{4})?$/);
    if (mm && MONTHS.indexOf(mm[1]) >= 0) {
      var now = new Date(), mi = MONTHS.indexOf(mm[1]);
      var y = mm[2] || String(mi > now.getMonth() ? now.getFullYear() - 1 : now.getFullYear()), m = y + '-' + String(mi + 1).padStart(2, '0');
      var u = new URL(location.href); u.searchParams.set('month', m);
      var monthly = /^\/(attendance|payroll|exceptions|changes|adjustments|roster|reports|leaves|gatepass)/.test(location.pathname);
      out.push({ label: 'Open ' + mm[1][0].toUpperCase() + mm[1].slice(1) + ' ' + y + (monthly ? ' on this page' : ' muster roll'), kind: 'Month',
                 href: monthly ? u.pathname + u.search : '/attendance/monthly?month=' + m });
    }
    (emps || []).forEach(function (e) {
      var hay = (e[1] + ' ' + e[2] + ' ' + e[3]).toLowerCase();
      if (words.every(function (w) { return hay.indexOf(w) >= 0; }) && (words.length || e[4]))
        out.push({ label: e[2], sub: '#' + e[1] + (e[3] ? ' · ' + e[3] : '') + (e[4] ? '' : ' · inactive'), kind: 'Employee',
                   href: '/attendance/employee/' + e[0] + '?month=' + curMonth(), alt: '/employees/' + e[0] });
    });
    pages.forEach(function (p) { if (words.every(function (w) { return p.label.toLowerCase().indexOf(w) >= 0; })) out.push(p); });
    items = out.slice(0, 40); sel = 0; paint();
  }
  function paint() {
    list.innerHTML = items.length ? items.map(function (it, i) {
      return '<a role="option" class="cmdk-item' + (i === sel ? ' sel' : '') + '" href="' + esc(it.href) + '" data-i="' + i + '"><span class="k">' + it.kind + '</span><b>' + esc(it.label) + '</b>' + (it.sub ? ' <span class="muted small">' + esc(it.sub) + '</span>' : '') + (it.alt ? '<span class="alt small" data-alt="' + esc(it.alt) + '">profile</span>' : '') + '</a>';
    }).join('') : '<div class="cmdk-empty muted">' + (emps ? 'Nothing found' : 'Loading…') + '</div>';
    var s = list.querySelector('.sel'); if (s) s.scrollIntoView({ block: 'nearest' });
  }
  q.addEventListener('input', render);
  q.addEventListener('keydown', function (e) {
    if (e.key === 'ArrowDown') { sel = Math.min(items.length - 1, sel + 1); paint(); e.preventDefault(); }
    else if (e.key === 'ArrowUp') { sel = Math.max(0, sel - 1); paint(); e.preventDefault(); }
    else if (e.key === 'Enter' && items[sel]) { location.href = items[sel].href; e.preventDefault(); }
    else if (e.key === 'Escape') close();
  });
  list.addEventListener('click', function (e) { var a = e.target.closest('[data-alt]'); if (a) { e.preventDefault(); location.href = a.dataset.alt; } });
  dlg.addEventListener('click', function (e) { if (e.target === dlg) close(); });
  document.getElementById('cmdk-open').addEventListener('click', open);
  document.addEventListener('keydown', function (e) {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); dlg.hidden ? open() : close(); }
  });
})();

/* ---------------------------------------------------------------- sortable tables: <table data-sort> - click a heading */
(function () {
  function val(td) {
    if (!td) return '';
    var t = (td.dataset.v !== undefined ? td.dataset.v : (td.textContent || '')).trim();
    var hm = t.match(/^(-?\d+):(\d\d)\b/); if (hm) return parseInt(hm[1], 10) * 60 + parseInt(hm[2], 10);
    var hr = t.match(/^(\d+)h(?: (\d+)m)?$/); if (hr) return parseInt(hr[1], 10) * 60 + parseInt(hr[2] || 0, 10);
    var n = t.replace(/[₹,\s]|x(?=\d)/g, '').match(/^-?\d+(\.\d+)?/);
    if (n && /^[₹\-\d.,\sx]+$|^\d+(\.\d+)?[a-z%]*$/i.test(t.replace(/\s.*$/, ''))) return parseFloat(n[0]);
    return t.toLowerCase();
  }
  document.querySelectorAll('table[data-sort]').forEach(function (t) {
    var head = t.tHead ? t.tHead.rows[0] : t.rows[0];
    if (!head) return;
    var body = t.tBodies[t.tBodies.length - 1];
    Array.prototype.forEach.call(head.cells, function (th, ci) {
      if (!th.textContent.trim() || th.hasAttribute('data-nosort')) return;
      th.classList.add('sortable'); th.tabIndex = 0; th.title = 'Sort by ' + th.textContent.trim();
      function go() {
        var dir = th.classList.contains('asc') ? -1 : 1;
        Array.prototype.forEach.call(head.cells, function (h) { h.classList.remove('asc', 'desc'); });
        th.classList.add(dir === 1 ? 'asc' : 'desc');
        var rows = Array.prototype.filter.call(body.rows, function (r) { return r !== head && r.cells.length === head.cells.length && !r.querySelector('th') && !r.classList.contains('grp-head'); });
        var tail = Array.prototype.filter.call(body.rows, function (r) { return r !== head && rows.indexOf(r) < 0; });
        rows.sort(function (a, b) {
          var x = val(a.cells[ci]), y = val(b.cells[ci]);
          if (x === '' && y !== '') return 1; if (y === '' && x !== '') return -1;
          return (typeof x === 'number' && typeof y === 'number' ? x - y : String(x).localeCompare(String(y), undefined, { numeric: true })) * dir;
        });
        rows.concat(tail.filter(function (r) { return !r.classList.contains('grp-head'); })).forEach(function (r) { body.appendChild(r); });
        t.querySelectorAll('tr.grp-head').forEach(function (r) { r.hidden = true; });
      }
      th.addEventListener('click', go);
      th.addEventListener('keydown', function (e) { if (e.key === 'Enter') go(); });
    });
  });
})();

/* ---------------------------------------------------------------- type-to-search pickers: <select data-combo> */
(function () {
  document.querySelectorAll('select[data-combo]').forEach(function (s) {
    var wrap = document.createElement('div'); wrap.className = 'combo';
    var inp = document.createElement('input'); inp.type = 'text'; inp.autocomplete = 'off'; inp.className = 'combo-input';
    inp.placeholder = s.dataset.combo || 'Type a name or ID…'; inp.setAttribute('aria-label', s.getAttribute('aria-label') || inp.placeholder);
    if (s.id) { inp.id = s.id + '-combo'; var lab = document.querySelector('label[for="' + s.id + '"]'); if (lab) lab.htmlFor = inp.id; }
    var ul = document.createElement('div'); ul.className = 'combo-list'; ul.hidden = true;
    s.parentNode.insertBefore(wrap, s); wrap.appendChild(inp); wrap.appendChild(ul); wrap.appendChild(s);
    s.classList.add('combo-native'); s.tabIndex = -1;
    var opts = Array.prototype.filter.call(s.options, function (o) { return o.value; }), shown = [], sel = 0;
    function sync() { var o = s.options[s.selectedIndex]; inp.value = o && o.value ? o.text : ''; }
    function show() {
      var words = inp.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
      var cur = s.options[s.selectedIndex]; if (cur && cur.text === inp.value) words = [];
      shown = opts.filter(function (o) { var t = o.text.toLowerCase(); return words.every(function (w) { return t.indexOf(w) >= 0; }); }).slice(0, 60);
      sel = 0; ul.innerHTML = shown.map(function (o, i) { return '<div class="combo-opt' + (i ? '' : ' sel') + '" data-i="' + i + '">' + o.text.replace(/</g, '&lt;') + '</div>'; }).join('') || '<div class="combo-none">No match</div>';
      ul.hidden = false;
    }
    function pick(i) { var o = shown[i]; if (!o) return; s.value = o.value; sync(); ul.hidden = true; s.dispatchEvent(new Event('change', { bubbles: true })); }
    inp.addEventListener('focus', function () { inp.select(); show(); });
    inp.addEventListener('input', show);
    inp.addEventListener('keydown', function (e) {
      var els = ul.querySelectorAll('.combo-opt');
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') { e.preventDefault(); if (ul.hidden) show(); sel = Math.max(0, Math.min(shown.length - 1, sel + (e.key === 'ArrowDown' ? 1 : -1))); els.forEach(function (el, i) { el.classList.toggle('sel', i === sel); }); if (els[sel]) els[sel].scrollIntoView({ block: 'nearest' }); }
      else if (e.key === 'Enter' && !ul.hidden) { e.preventDefault(); pick(sel); }
      else if (e.key === 'Escape') { ul.hidden = true; sync(); }
    });
    ul.addEventListener('mousedown', function (e) { var d = e.target.closest('.combo-opt'); if (d) { e.preventDefault(); pick(+d.dataset.i); } });
    inp.addEventListener('blur', function () { setTimeout(function () {
      ul.hidden = true;
      if (!inp.value.trim() && s.value && s.options[0] && !s.options[0].value) { s.selectedIndex = 0; s.dispatchEvent(new Event('change', { bubbles: true })); }
      sync(); }, 120); });
    if (s.required) { inp.required = true; s.required = false; s.form && s.form.addEventListener('submit', function (e) { if (!s.value) { e.preventDefault(); inp.focus(); show(); } }, true); }
    sync();
  });
})();

/* ---------------------------------------------------------------- keyboard: [ and ] = previous / next (where a page offers it) */
document.addEventListener('keydown', function (e) {
  if (e.ctrlKey || e.metaKey || e.altKey || /INPUT|SELECT|TEXTAREA/.test((document.activeElement || {}).tagName || '')) return;
  var a = e.key === '[' ? document.querySelector('[data-key-prev]') : e.key === ']' ? document.querySelector('[data-key-next]') : null;
  if (a && a.href) location.href = a.href;
});
