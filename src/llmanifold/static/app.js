// llmanifold admin dashboard. Plain JS, polls the admin API.
// Words used on screen: a "model" is something llmanifold can send requests to (an
// endpoint in the config); an "alias flow" is a name clients ask for (a model in the config).
(() => {
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];
  // agent CLIs run on the llmanifold host: no address; only Claude Code takes a key (a `claude setup-token` token)
  const CLI_LABEL = { 'claude-code': 'claude code cli', 'codex-cli': 'codex cli', opencode: 'opencode cli' };
  const isCli = (d) => d in CLI_LABEL;
  const DECIDERS = ['systemone', 'decide'];     // engines that answer typed questions and nothing else
  const where = (sp) => (sp.steps ? sp.steps.join(' → ') : isCli(sp.dialect) ? 'on this host' : sp.url);
  const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const num = (n) => (n == null ? '–' : n >= 1e6 ? (n / 1e6).toFixed(1) + 'M' : n >= 1e4 ? (n / 1e3).toFixed(1) + 'k' : n.toLocaleString());
  const secs = (ms) => (ms == null ? '–' : ms < 1000 ? ms + ' ms' : (ms / 1000).toFixed(ms < 10000 ? 2 : 1) + ' s');
  const ago = (ts) => {
    if (!ts) return 'never';
    const s = Math.max(0, Date.now() / 1000 - ts);
    if (s < 60) return Math.round(s) + 's ago';
    if (s < 3600) return Math.round(s / 60) + 'm ago';
    if (s < 86400) return Math.round(s / 3600) + 'h ago';
    return Math.round(s / 86400) + 'd ago';
  };
  const clock = (ts) => new Date(ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
  const when = (ts) => {
    const d = new Date(ts * 1000);
    return Date.now() / 1000 - ts > 86400
      ? d.toLocaleString([], { weekday: 'short', hour: '2-digit', minute: '2-digit' }) : clock(ts);
  };
  const enc = encodeURIComponent;

  let status = null, who = null, cfg = null, view = 'overview', lastOk = 0;
  const canEdit = () => !!(status && status.editable);

  async function api(path, opts = {}) {
    const r = await fetch(path, { headers: { 'Content-Type': 'application/json' }, ...opts });
    let body = null;
    try { body = await r.json(); } catch (_) { /* empty */ }
    if (!r.ok) throw new Error((body && (body.error || body.message)) || `HTTP ${r.status}`);
    return body;
  }
  const post = (path, body, method = 'POST') => api(path, { method, body: JSON.stringify(body || {}) });

  function banner(msg) {
    const b = $('#banner');
    b.hidden = !msg;
    b.textContent = msg || '';
  }

  function confirmAction(title, text, okLabel = 'Confirm', danger = false) {
    const d = $('#confirm');
    $('#confirm-title').textContent = title;
    $('#confirm-text').textContent = text;
    $('#confirm-ok').textContent = okLabel;
    $('#confirm-ok').className = danger ? 'danger' : '';
    return new Promise((res) => {
      d.addEventListener('close', () => res(d.returnValue === 'ok'), { once: true });
      d.returnValue = '';
      d.showModal();
    });
  }
  function formError(form, msg) {
    const p = $('.form-error', form);
    p.hidden = !msg;
    p.textContent = msg || '';
  }
  document.addEventListener('click', (ev) => {
    const c = ev.target.closest('[data-close]');
    if (c) c.closest('dialog').close();
  });

  // ------------------------------------------------------------- navigation
  const VIEWS = {
    overview: ['Overview', 'Alias flows, their models, and what each lane is doing'],
    requests: ['Requests', 'How much traffic, who served it, and how fast'],
    access: ['Models and tokens', 'What llmanifold can send requests to, and who may use it'],
    test: ['Test', 'Send a real request to a flow or to one model, and see what comes back'],
    setup: ['Setup', 'The CLIs and engines on this computer, and how llmanifold runs here'],
  };
  function show(v) {
    view = VIEWS[v] ? v : 'overview';
    $$('.view').forEach((el) => (el.hidden = el.id !== 'view-' + view));
    $$('.side nav a').forEach((a) => a.classList.toggle('active', a.dataset.view === view));
    $('#title').textContent = VIEWS[view][0];
    $('#subtitle').textContent = VIEWS[view][1];
    hideTip();
    refreshView(true);
  }
  window.addEventListener('hashchange', () => show(location.hash.slice(1)));

  // ------------------------------------------------------------- overview
  function laneState(e) {
    if (e.draining) return 'paused';
    if (!e.healthy || e.cooling_s) return 'down';
    return e.load > 0 ? 'busy' : 'idle';
  }
  function laneNow(e, st) {
    if (st === 'paused') return e.inflight ? 'paused: finishing what it already has' : 'paused: gets no new requests';
    if (st === 'down' && e.healthy && e.cooling_s) return `stalled: skipped for ${e.cooling_s}s more, then one request at a time`;
    if (st === 'down') return e.last_error || 'not answering';
    if (e.capacity < e.max_concurrency && !(e.current && e.current.length)) return 'idle: one request at a time until one gets an answer';
    if (e.current && e.current.length) return e.current.join(', ');
    if (e.probe_busy > e.inflight) return 'busy: serving a client that bypassed llmanifold';
    return 'idle';
  }
  function balanceText(balance) {
    if (!balance || !balance.length) return '';
    const sym = { USD: '$', CNY: '¥' };
    return balance.map((b) => {
      const n = Number(b.amount), amt = Number.isFinite(n) ? n.toFixed(2) : b.amount;
      return sym[b.currency] ? sym[b.currency] + amt : `${amt} ${b.currency}`.trim();
    }).join(' + ') + ' left';
  }
  function quotaText(quota) {
    if (!quota || !quota.length) return '';
    const span = (s) => (s >= 6 * 86400 ? 'weekly' : s >= 86400 ? Math.round(s / 86400) + '-day'
      : s >= 3600 ? Math.round(s / 3600) + '-hour' : s ? Math.round(s / 60) + '-minute' : '');
    const spans = quota.map((q) => span(q.window_seconds));
    return quota.map((q, i) => {
      const left = Math.max(0, 100 - Math.round(q.used_percent)), secs = q.reset_at ? q.reset_at - Date.now() / 1000 : 0;
      const reset = secs > 0 ? `, resets in ${secs >= 172800 ? Math.round(secs / 86400) + 'd' : secs >= 3600 ? Math.round(secs / 3600) + 'h' : Math.max(1, Math.round(secs / 60)) + 'm'}` : '';
      // two windows of one length (a week of everything, a week of one model): say which
      const which = q.scope && (!spans[i] || spans.filter((s) => s === spans[i]).length > 1) ? `${spans[i]} ${q.scope}`.trim() : spans[i];
      return `${left}% of ${which} quota left${reset}`.replace('of  quota', 'of quota');
    }).join(' · ');
  }
  // What a chain does, step by step, with the models behind each step's flow.
  const SEQ = {
    transcribe: ['Speech to text', 'only if the request has speech'],
    decide: ['Pick who answers', ''],
    chat: ['Answer', ''],
    speak: ['Text to speech', 'only if speech is asked for'],
  };
  const flowByName = (n) => status.models.find((m) => m.name === n) || status.models.find((m) => m.aliases.includes(n));
  // In the chain dialog a step can name a model instead of a flow ("+name"): saving makes a flow for it.
  function stepModels(flow, verb) {
    if (flow.startsWith('+')) return { pool: status.endpoints.filter((e) => e.name === flow.slice(1)), fallback: [] };
    const m = flowByName(flow), live = (names) => names.map((n) => status.endpoints.find((e) => e.name === n)).filter(Boolean);
    // a flow can also hold engines that only transcribe or only decide: other work is never sent to those
    const fits = (e) => {
      if (DECIDERS.includes(e.dialect)) return verb === 'decide';
      if (verb === 'speak') return e.sequence ? e.sequence[e.sequence.length - 1].verb === 'speak' : e.dialect !== 'whisper-cpp';
      return true;
    };
    return m ? { pool: live(m.pool).filter(fits), fallback: live(m.fallback).filter(fits) } : { pool: [], fallback: [] };
  }
  const stepFlow = (flow) => (!flow ? '' : flow.startsWith('+') ? `new flow ${flow.slice(1)}` : `flow ${flow}`);
  function stepWho(flow, verb) {
    if (!flow) return '<i>not picked yet</i>';
    const { pool, fallback } = stepModels(flow, verb);
    const name = (e) => `<b>${esc(e.name)}</b>${e.sequence ? ' <i>(chain)</i>' : e.model && e.model !== e.name ? ` <i>(${esc(e.model)})</i>` : ''}`;
    return (pool.map(name).join(' or ') || (fallback.length ? '' : '<b class="bad">no model</b>'))
      + (fallback.length ? `${pool.length ? ', else ' : ''}${fallback.map(name).join(', else ')}` : '');
  }
  function stepState(chain, flow, verb) {
    if (!flow) return '';
    const { pool, fallback } = stepModels(flow, verb), all = [...pool, ...fallback], name = (flowByName(flow) || {}).name;
    if (!all.some((e) => !['down', 'paused'].includes(laneState(e)))) return 'down';
    return chain.inflight && all.some((e) => (e.flow_inflight || {})[name]) ? 'busy' : '';
  }
  function seqHtml(chain) {
    const steps = chain.sequence.map((s, i) => {
      const [title, note] = SEQ[s.verb];
      const node = `<div class="seq-node ${stepState(chain, s.flow, s.verb)}"><span class="k">${i + 1} · ${title}</span>
        <span class="who">${stepWho(s.flow, s.verb)}</span><small>${esc(stepFlow(s.flow))}</small>${note ? `<small>${note}</small>` : ''}</div>`;
      const routes = !s.routes ? '' : `<ul class="seq-routes">${s.routes.map((r) => `<li class="${stepState(chain, r.to, 'chat')}">
        <span class="chip amber">${esc(r.label)}</span><span class="to"><span class="who">${stepWho(r.to, 'chat')}</span>
        <small>${esc([stepFlow(r.to), r.when && `when: ${r.when}`, r.default && 'used if unsure'].filter(Boolean).join(' · '))}</small></span></li>`).join('')}</ul>`;
      return `<li class="seq-step">${node}${routes}</li>`;
    }).join('');
    return `<ol class="seq" aria-label="Steps of ${esc(chain.name)}">${steps}</ol>`;
  }
  const seqLines = (seq) => seq.map((s, i) => `<div>${i + 1}. ${SEQ[s.verb][0]}: ${s.routes
    ? `${stepWho(s.flow, s.verb)}, then ${s.routes.map((r) => `${esc(r.label)} → ${stepWho(r.to, 'chat')}`).join(' / ')}`
    : stepWho(s.flow, s.verb)}</div>`).join('');
  function laneHtml(e, flow, fallback) {
    const st = laneState(e);
    const tags = [e.metered ? 'paid' : '', fallback ? (e.overflow_at ? `fallback · helps at ${e.overflow_at} waiting` : 'fallback') : '',
      e.dialect === 'anthropic' ? 'anthropic api' : '', CLI_LABEL[e.dialect] || '',
      e.steps ? `chain · ${e.inflight}/${e.max_concurrency} in use` : '']
      .filter(Boolean).join(' · ');
    const asks = e.steps ? `${e.steps.length} step${e.steps.length === 1 ? '' : 's'}` : e.model || flow;
    const asksTitle = e.steps ? 'The steps are drawn below' : e.model ? 'Model name sent to this engine' : 'Sends the name the client asked for';
    const pause = e.draining
      ? `<button class="small" data-resume="${esc(e.name)}">Resume</button>`
      : `<button class="small secondary" data-pause="${esc(e.name)}">Pause</button>`;
    const left = [balanceText(e.balance), quotaText(e.quota)].filter(Boolean).join(' · ');
    const settings = `<button class="small secondary edit-only" data-edit-model="${esc(e.name)}">${e.steps ? 'Edit steps' : 'Settings'}</button>`;
    const fm = status.models.find((m) => m.name === flow) || {}, lim = (fm.limits || {})[e.name] || {};
    const own = [lim.max_concurrency ? `${(e.flow_inflight || {})[flow] || 0}/${lim.max_concurrency} from here` : '',
      lim.rate_limit ? `${lim.rate_limit}/min` : ''].filter(Boolean).join(' · ');
    const limits = `<button class="small secondary edit-only ${own ? 'set' : ''}" data-limits="${esc(e.name)}" data-flow="${esc(flow)}"
      data-fallback="${fallback ? 1 : ''}" title="This flow's limits for ${esc(e.name)}">Limits</button>`;
    const remove = `<button class="small icon edit-only" data-remove-member="${esc(e.name)}" data-flow="${esc(flow)}"
      aria-label="Remove ${esc(e.name)} from ${esc(flow)}" title="Remove from this flow">✕</button>`;
    return `<div class="lane ${st} ${fallback ? 'fallback' : ''}" data-lane="${esc(e.name)}">
      <span class="st" title="${st}"></span>
      <span class="ln">${esc(e.name)}<span class="asks" title="${esc(asksTitle)}">(${esc(asks)})</span>${left ? `<em class="left">${esc(left)}</em>` : ''}<small>${esc([tags || `${e.inflight}/${e.max_concurrency} in use`, own].filter(Boolean).join(' · '))}</small></span>
      <span class="now" title="${esc(laneNow(e, st))}">${esc(laneNow(e, st))}</span>
      ${e.inflight > 1 && e.tps_now
    ? `<span class="speed" title="All ${e.inflight} requests running on this model, added together${e.tps ? `; about ${e.tps} t/s each` : ''}">${e.tps_now.toFixed(1)} t/s<small>total of ${e.inflight}</small></span>`
    : `<span class="speed">${e.tps ? e.tps + ' t/s' : '–'}<small>${e.ttft ? 'first ' + e.ttft + 's' : num(e.requests) + ' served'}</small></span>`}
      <span class="lane-act">${pause}${limits}${settings}${remove}</span></div>${e.sequence ? seqHtml(e) : ''}`;
  }
  function drawPipes(row) {
    const cell = $('.pipes-cell', row), svg = $('svg.pipes', row), lanes = $('.lanes', row), intake = $('.intake', row);
    if (!cell || !svg || !lanes || !intake) return;
    const box = cell.getBoundingClientRect(), h = box.height, w = box.width;
    if (!h || !w) return;
    svg.setAttribute('viewBox', `0 0 ${w} ${h}`);
    const ib = $('.name', intake).getBoundingClientRect(), y0 = ib.top - box.top + ib.height / 2;
    svg.innerHTML = $$('.lane', lanes).map((ln) => {
      const r = ln.getBoundingClientRect(), y = r.top - box.top + r.height / 2;
      const cls = ['busy', 'fallback', 'down', 'paused'].filter((c) => ln.classList.contains(c))
        .map((c) => (c === 'fallback' ? 'fb' : c)).join(' ');
      return `<path class="${cls}" d="M0 ${y0} C ${w / 2} ${y0}, ${w / 2} ${y}, ${w} ${y}"/>`;
    }).join('');
  }
  function renderOverview() {
    const s = status, c = s.counters;
    const done = c.ok + c.errors, tps = s.tps || {};
    const tiles = [
      [num(c.requests), 'requests since start', ''],
      [done ? Math.round((100 * c.ok) / done) + '%' : '–', 'succeeded', 'good'],
      [num(c.fallbacks), 'fell back', ''],
      [num(c.metered), 'served by paid APIs', ''],
      [String(s.queue.length), 'waiting now', s.queue.length ? '' : 'good'],
      [tps.current ? tps.current.toFixed(1) : '–', 'tokens/s now', ''],
      [tps.average != null ? tps.average.toFixed(1) : '–', 'average tokens/s', ''],
    ];
    $('#tiles').innerHTML = tiles.map(([k, l, cls]) => `<div class="tile"><div class="k ${cls}">${k}</div><div class="l">${l}</div></div>`).join('');
    const byName = Object.fromEntries(s.endpoints.map((e) => [e.name, e]));
    // which chains send work to a flow, by the names clients know those chains by
    const stepOf = {};
    for (const e of s.endpoints) {
      const known = s.models.filter((m) => m.pool.includes(e.name) || m.fallback.includes(e.name)).map((m) => m.name);
      for (const st of e.sequence || []) for (const f of [st.flow, ...(st.routes || []).map((r) => r.to)]) {
        const to = (flowByName(f) || {}).name;
        if (to) (stepOf[to] = stepOf[to] || new Set()), (known.length ? known : [e.name]).forEach((n) => stepOf[to].add(n));
      }
    }
    const row = (m) => {
      const pool = m.pool.map((n) => byName[n]).filter(Boolean);
      const fb = m.fallback.map((n) => byName[n]).filter(Boolean);
      const chips = [
        m.default ? '<span class="chip">default</span>' : '',
        `<span class="chip ${m.auth === 'token' ? 'amber' : ''}">${m.auth === 'token' ? 'token required' : 'open'}</span>`,
        m.context ? `<span class="chip">${num(m.context)} ctx</span>` : '',
        m.queued ? `<span class="chip amber">${m.queued} waiting</span>` : '',
        m.warning ? `<span class="chip warn" title="${esc(m.warning)}">paid for anyone</span>` : '',
        stepOf[m.name] ? `<span class="chip" title="Clients can ask for it directly too">step in ${esc([...stepOf[m.name]].join(', '))}</span>` : '',
      ].join('');
      return `<div class="model-row" data-flow="${esc(m.name)}">
        <div class="intake"><span class="name">${esc(m.name)}</span>
          ${m.aliases.length ? `<span class="aliases">also ${esc(m.aliases.join(', '))}</span>` : ''}
          <div class="meta">${chips}</div>
          <div class="flow-actions edit-only">
            <button class="small secondary" data-add-member="${esc(m.name)}">Add model</button>
            <button class="small secondary" data-flow-settings="${esc(m.name)}">Settings</button>
            <button class="small ghost" data-delete-flow="${esc(m.name)}">Delete flow</button>
          </div></div>
        <div class="pipes-cell"><svg class="pipes" aria-hidden="true"></svg></div>
        <div class="lanes">${pool.map((e) => laneHtml(e, m.name, false)).join('')}${fb.map((e) => laneHtml(e, m.name, true)).join('')}
          ${!pool.length && !fb.length ? '<div class="empty">No models in this flow.</div>' : ''}</div>
      </div>`;
    };
    const chained = s.models.filter((m) => [...m.pool, ...m.fallback].some((n) => (byName[n] || {}).sequence));
    const plain = s.models.filter((m) => !chained.includes(m));
    const group = (title, list) => (list.length ? `<h3 class="flow-group">${title}</h3>${list.map(row).join('')}` : '');
    $('#manifold').innerHTML = (chained.length
      ? group('Chains: several models in order', chained) + group('Straight to a model', plain) : plain.map(row).join(''))
      || `<div class="panel empty">No alias flows yet. ${s.setup_needed && canEdit() ? 'Start with <a href="#setup">Setup</a>: it finds the CLIs on this computer and adds their models.'
      : canEdit() ? 'Create one with “New alias flow”.' : 'Add one to the config file.'}</div>`;
    $$('.model-row').forEach(drawPipes);
    $('#queue').innerHTML = s.queue.length
      ? s.queue.map((q) => `<div class="q"><span>${esc(q.model)}</span><span>${esc(q.priority)}</span><span>${q.waiting_s}s</span></div>`).join('')
      : '<div class="empty">Nothing is waiting. Every request found a free lane.</div>';
  }

  // ------------------------------------------------------------- charts
  // Categorical slots validated (dataviz validator, dark, surface #151914): fixed order, never cycled.
  const SLOTS = ['#c08936', '#269c84', '#5a7fd9', '#d8657a', '#9a74dc', '#8aa02f'];
  const OTHER = '#6f7766';
  const FAIL = 'var(--bad)';
  const tip = $('#tooltip');
  function hideTip() { tip.hidden = true; }
  function showTip(x, y, html) {
    tip.innerHTML = html;
    tip.hidden = false;
    const r = tip.getBoundingClientRect();
    let left = x + 14, top = y + 14;
    if (left + r.width > innerWidth - 8) left = x - r.width - 14;
    if (top + r.height > innerHeight - 8) top = y - r.height - 14;
    tip.style.left = Math.max(8, left) + 'px';
    tip.style.top = Math.max(8, top) + 'px';
  }
  // clean axis ticks: a 1/2/5 step, about four intervals, whole numbers for counts
  function niceScale(v, integer = false) {
    v = v > 0 ? v : 1;
    let step = v / 4;
    const p = Math.pow(10, Math.floor(Math.log10(step))), f = step / p;
    step = (f <= 1 ? 1 : f <= 2 ? 2 : f <= 5 ? 5 : 10) * p;
    if (integer) step = Math.max(1, Math.round(step));
    const max = Math.ceil(v / step) * step;
    const ticks = [];
    for (let t = 0; t <= max + step / 2; t += step) ticks.push(t);
    return { max, ticks };
  }
  const tickFmt = (v) => (v >= 1000 ? (v / 1000).toLocaleString() + 'k' : (Math.round(v * 100) / 100).toLocaleString());

  function seriesColors(names) {
    // color follows the model (its position in the config), never its rank in this range
    const order = hist.endpoints;
    return Object.fromEntries(names.map((n) => {
      const i = order.indexOf(n);
      return [n, i >= 0 && i < SLOTS.length ? SLOTS[i] : OTHER];
    }));
  }
  function legendHtml(series, kind) {
    if (series.length < 2) return '';
    return `<ul class="legend">${series.map((s) => `<li><span class="key ${kind}" style="--c:${s.color}"></span>${esc(s.name)}</li>`).join('')}</ul>`;
  }
  function xLabels(buckets, plotW, left) {
    const n = buckets.length, want = Math.max(2, Math.floor(plotW / 110)), step = Math.max(1, Math.ceil(n / want));
    const band = plotW / n, out = [];
    const fmt = hist.bucket >= 3600
      ? (t) => new Date(t * 1000).toLocaleString([], { weekday: 'short', hour: '2-digit' })
      : (t) => new Date(t * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    for (let i = 0; i < n; i += step) out.push(`<text x="${left + band * i + band / 2}" y="0" text-anchor="middle">${esc(fmt(buckets[i].t))}</text>`);
    return out.join('');
  }
  function bucketTitle(b) {
    const a = new Date(b.t * 1000), z = new Date((b.t + hist.bucket) * 1000);
    const o = hist.bucket >= 3600 ? { weekday: 'short', hour: '2-digit', minute: '2-digit' } : { hour: '2-digit', minute: '2-digit' };
    return `${a.toLocaleString([], o)} – ${z.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
  }
  function roundTop(x, y, w, h, r) {
    r = Math.min(r, h, w / 2);
    return `M${x},${y + h}V${y + r}Q${x},${y} ${x + r},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + h}Z`;
  }

  // stacked columns of successful requests per model, with a failures strip under the axis
  function drawColumns(host, card) {
    const W = host.clientWidth || 600, H = 210, L = 44, R = 10, T = 8, B = 22, STRIP = 24;
    const plotW = W - L - R, plotH = H - T - B, n = hist.buckets.length, band = plotW / n;
    const bw = Math.max(1, Math.min(24, band - 2));
    const names = card.series.map((s) => s.name);
    const totals = hist.buckets.map((b) => names.reduce((a, nm) => a + (b.requests[nm] || 0), 0));
    const { max, ticks } = niceScale(Math.max(...totals, 1), true);
    const y = (v) => T + plotH - (v / max) * plotH;
    const grid = ticks.map((t) => `<line class="grid" x1="${L}" x2="${W - R}" y1="${y(t)}" y2="${y(t)}"/>
      <text class="tick" x="${L - 6}" y="${y(t) + 3}" text-anchor="end">${tickFmt(t)}</text>`).join('');
    let marks = '';
    hist.buckets.forEach((b, i) => {
      const x = L + band * i + (band - bw) / 2;
      let base = y(0);
      const segs = card.series.map((s) => [s, b.requests[s.name] || 0]).filter(([, v]) => v > 0);
      segs.forEach(([s, v], k) => {
        const h = (v / max) * plotH, top = base - h;
        const gap = k > 0 ? 2 : 0;                              // 2px surface gap between stacked segments
        const hh = Math.max(0.5, h - gap);
        marks += k === segs.length - 1
          ? `<path d="${roundTop(x, top, bw, hh, 4)}" fill="${s.color}"/>`
          : `<rect x="${x}" y="${top}" width="${bw}" height="${hh}" fill="${s.color}"/>`;
        base = top;
      });
    });
    const maxErr = Math.max(...hist.buckets.map((b) => b.errors), 0);
    const sy = H + 6;
    let strip = '';
    if (maxErr) {
      hist.buckets.forEach((b, i) => {
        if (!b.errors) return;
        const h = Math.max(3, (b.errors / maxErr) * (STRIP - 8));
        strip += `<path d="${roundTop(L + band * i + (band - bw) / 2, sy + STRIP - 4 - h, bw, h, 2)}" fill="${FAIL}"/>`;
      });
    }
    const failLabel = `<text class="tick" x="${L - 6}" y="${sy + STRIP - 6}" text-anchor="end">failed</text>
      <line class="axis" x1="${L}" x2="${W - R}" y1="${sy + STRIP - 4}" y2="${sy + STRIP - 4}"/>
      ${maxErr ? '' : `<text class="tick" x="${L + 4}" y="${sy + STRIP - 8}">none</text>`}`;
    host.innerHTML = `<svg viewBox="0 0 ${W} ${H + STRIP + 10}" width="${W}" height="${H + STRIP + 10}" role="img" aria-label="${esc(card.title)}">
      ${grid}<line class="axis" x1="${L}" x2="${W - R}" y1="${y(0)}" y2="${y(0)}"/>
      <g class="marks">${marks}</g><g class="xl" transform="translate(0 ${H - 6})">${xLabels(hist.buckets, plotW, L)}</g>
      ${failLabel}${strip}<rect class="hover-band" x="0" y="${T}" width="0" height="${H + STRIP - T}" visibility="hidden"/>
      <rect class="hit" x="${L}" y="${T}" width="${plotW}" height="${H + STRIP - T}"/></svg>`;
    hover(host, L, band, (i, svg) => {
      const hb = $('.hover-band', svg);
      hb.setAttribute('x', L + band * i);
      hb.setAttribute('width', band);
      hb.setAttribute('visibility', 'visible');
      const b = hist.buckets[i];
      const rows = card.series.filter((s) => b.requests[s.name]).map((s) =>
        `<div class="tr"><span class="key bar" style="--c:${s.color}"></span><b>${num(b.requests[s.name])}</b><span>${esc(s.name)}</span></div>`);
      if (b.errors) rows.push(`<div class="tr"><span class="key bar" style="--c:${FAIL}"></span><b>${num(b.errors)}</b><span>failed</span></div>`);
      return `<div class="th">${esc(bucketTitle(b))}</div>${rows.join('') || '<div class="tr muted">no requests</div>'}`;
    }, (svg) => $('.hover-band', svg).setAttribute('visibility', 'hidden'));
  }

  // one line per series over the buckets; null values leave gaps
  function drawLines(host, card) {
    const W = host.clientWidth || 600, H = 190, L = 44, R = 10, T = 8, B = 22;
    const plotW = W - L - R, plotH = H - T - B, n = hist.buckets.length, band = plotW / n;
    const all = card.series.flatMap((s) => s.values.filter((v) => v != null));
    const { max, ticks } = niceScale(Math.max(...all, 0) * 1.05);
    const x = (i) => L + band * i + band / 2, y = (v) => T + plotH - (v / max) * plotH;
    const grid = ticks.map((t) => `<line class="grid" x1="${L}" x2="${W - R}" y1="${y(t)}" y2="${y(t)}"/>
      <text class="tick" x="${L - 6}" y="${y(t) + 3}" text-anchor="end">${card.tick(t)}</text>`).join('');
    const lines = card.series.map((s) => {
      // intervals with no traffic are skipped, not drawn as zero: quiet isn't slow
      let d = '';
      const pts = s.values.map((v, i) => [v, i]).filter(([v]) => v != null);
      pts.forEach(([v, i], k) => { d += `${k ? 'L' : 'M'}${x(i).toFixed(1)},${y(v).toFixed(1)}`; });
      const dotAt = new Set(pts.length ? [pts[pts.length - 1][1]] : []);     // end dot (and the only dot if one point)
      const dots = [...dotAt].map((i) => `<circle cx="${x(i)}" cy="${y(s.values[i])}" r="4" fill="${s.color}" class="ring"/>`).join('');
      return `<path d="${d}" stroke="${s.color}" class="line"/>${dots}`;
    }).join('');
    host.innerHTML = `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img" aria-label="${esc(card.title)}">
      ${grid}<line class="axis" x1="${L}" x2="${W - R}" y1="${y(0)}" y2="${y(0)}"/>
      <g class="marks">${lines}</g><g class="xl" transform="translate(0 ${H - 6})">${xLabels(hist.buckets, plotW, L)}</g>
      <line class="crosshair" x1="0" x2="0" y1="${T}" y2="${T + plotH}" visibility="hidden"/><g class="hover-dots"></g>
      <rect class="hit" x="${L}" y="${T}" width="${plotW}" height="${plotH}"/></svg>`;
    hover(host, L, band, (i, svg) => {
      const ch = $('.crosshair', svg);
      ch.setAttribute('x1', x(i)); ch.setAttribute('x2', x(i)); ch.setAttribute('visibility', 'visible');
      $('.hover-dots', svg).innerHTML = card.series.filter((s) => s.values[i] != null)
        .map((s) => `<circle cx="${x(i)}" cy="${y(s.values[i])}" r="4" fill="${s.color}" class="ring"/>`).join('');
      const rows = card.series.map((s) => `<div class="tr"><span class="key line" style="--c:${s.color}"></span>
        <b>${s.values[i] == null ? '–' : card.fmt(s.values[i])}</b><span>${esc(s.name)}</span></div>`);
      return `<div class="th">${esc(bucketTitle(hist.buckets[i]))}</div>${rows.join('')}`;
    }, (svg) => { $('.crosshair', svg).setAttribute('visibility', 'hidden'); $('.hover-dots', svg).innerHTML = ''; });
  }

  function hover(host, L, band, onMove, onLeave) {
    const svg = $('svg', host), hit = $('.hit', svg);
    const at = (ev) => {
      const r = svg.getBoundingClientRect();
      const i = Math.floor((ev.clientX - r.left - L) / band);
      return Math.max(0, Math.min(hist.buckets.length - 1, i));
    };
    hit.addEventListener('pointermove', (ev) => showTip(ev.clientX, ev.clientY, onMove(at(ev), svg)));
    hit.addEventListener('pointerleave', () => { hideTip(); onLeave(svg); });
  }

  function tableHtml(card) {
    const cols = card.series.map((s) => `<th>${esc(s.name)}</th>`).join('') + (card.kind === 'columns' ? '<th>failed</th>' : '');
    const rows = hist.buckets.map((b, i) => `<tr><td class="mono">${esc(bucketTitle(b))}</td>${card.series.map((s) =>
      `<td class="mono">${card.kind === 'columns' ? num(b.requests[s.name] || 0) : s.values[i] == null ? '–' : card.fmt(s.values[i])}</td>`).join('')}
      ${card.kind === 'columns' ? `<td class="mono">${num(b.errors)}</td>` : ''}</tr>`).reverse().join('');
    return `<div class="table-wrap"><table class="grid"><thead><tr><th>Time</th>${cols}</tr></thead><tbody>${rows}</tbody></table></div>`;
  }

  // ------------------------------------------------------------- requests
  let range = '1h', hist = null, histAt = 0, histKey = '';
  const openTables = new Set();
  function chartCards() {
    const used = hist.endpoints.filter((n) => hist.buckets.some((b) => b.requests[n] || b.tps[n] != null));
    const colors = seriesColors(used);
    const series = (vals) => used.map((n) => ({ name: n, color: colors[n], values: hist.buckets.map((b) => vals(b, n)) }))
      .filter((s) => s.values.some((v) => v != null));
    return [
      { id: 'volume', kind: 'columns', title: 'Requests', sub: 'Successful requests per interval, by the model that answered',
        series: used.map((n) => ({ name: n, color: colors[n] })) },
      { id: 'speed', kind: 'lines', title: 'Output speed', sub: 'Average tokens per second while generating',
        series: series((b, n) => b.tps[n] ?? null), fmt: (v) => v.toFixed(1) + ' t/s', tick: (v) => tickFmt(v) },
      { id: 'ttft', kind: 'lines', title: 'Time to first token', sub: 'Across all models: typical (median) and slow (95th percentile)',
        series: [
          { name: 'median', color: SLOTS[2], values: hist.buckets.map((b) => b.ttft_p50) },
          { name: '95th percentile', color: SLOTS[3], values: hist.buckets.map((b) => b.ttft_p95) },
        ], fmt: (v) => secs(v), tick: (v) => (v >= 1000 ? (v / 1000).toFixed(v >= 10000 ? 0 : 1) + 's' : Math.round(v) + 'ms') },
    ];
  }
  function drawCharts() {
    const holder = $('#charts');
    const cards = chartCards();
    holder.innerHTML = cards.map((c) => `<section class="panel chart-card" data-chart="${c.id}">
      <div class="panel-head"><div><h2>${esc(c.title)}</h2><p class="muted small">${esc(c.sub)}</p></div>
        <button class="small ghost" data-table="${c.id}" aria-pressed="${openTables.has(c.id)}">${openTables.has(c.id) ? 'Hide table' : 'Show as table'}</button></div>
      ${legendHtml(c.series, c.kind === 'columns' ? 'bar' : 'line')}
      <div class="plot"></div><div class="data-table" ${openTables.has(c.id) ? '' : 'hidden'}></div></section>`).join('');
    cards.forEach((c) => {
      const el = $(`[data-chart="${c.id}"]`, holder);
      const plot = $('.plot', el);
      if (c.kind === 'lines' && !c.series.length) plot.innerHTML = '<div class="empty">No data in this range yet.</div>';
      else if (c.kind === 'columns') drawColumns(plot, c);
      else drawLines(plot, c);
      if (openTables.has(c.id)) $('.data-table', el).innerHTML = tableHtml(c);
    });
    holder.dataset.cards = JSON.stringify(cards.map((c) => c.id));
  }
  async function renderRequests(force = false) {
    if (!force && hist && Date.now() - histAt < 15000) return;
    $('#charts').classList.add('loading');
    const h = await api('/api/history?range=' + range);
    $('#charts').classList.remove('loading');
    histAt = Date.now();
    const key = JSON.stringify([h.start, h.totals, h.buckets.length, h.problems.length && h.problems[0].id]);
    if (!force && key === histKey) return;
    histKey = key;
    hist = h;
    const t = h.totals;
    const tiles = [
      [num(t.requests), 'requests'],
      [t.requests ? Math.round((100 * t.ok) / t.requests) + '%' : '–', 'succeeded'],
      [secs(t.ttft_p50), 'typical first token'],
      [secs(t.ttft_p95), 'slow first token (p95)'],
      [num(t.tokens_out), 'tokens generated'],
      [`${num(t.fallbacks)} / ${num(t.metered)}`, 'fell back / paid'],
    ];
    $('#req-tiles').innerHTML = tiles.map(([k, l]) => `<div class="tile"><div class="k">${k}</div><div class="l">${l}</div></div>`).join('');
    drawCharts();
    const top = Math.max(1, ...h.callers.map((c) => c.requests));
    $('#callers tbody').innerHTML = h.callers.map((c) => `<tr>
      <td class="wrap"><b>${esc(c.client || '?')}</b> <span class="chip">${c.token ? 'token' : 'no token'}</span>${c.background ? ` <span class="chip">${num(c.background)} background</span>` : ''}</td>
      <td class="mono"><span class="share" style="--w:${Math.round((100 * c.requests) / top)}%"></span>${num(c.requests)}</td>
      <td class="mono ${c.errors ? 'bad' : ''}">${num(c.errors)}</td>
      <td class="mono">${num(c.fallbacks)}</td>
      <td class="mono">${num(c.metered)}</td>
      <td class="mono">${num(c.tokens_in)} / ${num(c.tokens_out)}</td>
      <td class="chain wrap">${esc(c.flows.join(', ') || '–')}</td>
      <td class="mono">${ago(c.last)}</td></tr>`).join('')
      || '<tr><td colspan="8" class="empty">No requests in this range.</td></tr>';
    $('#problems tbody').innerHTML = h.problems.slice(0, 10).map((r) => {
      const trail = (r.attempts || []).filter((a) => a.trigger || a.skipped).map((a) => `${a.endpoint}: ${a.skipped || a.trigger}`).join('; ');
      const what = r.ok ? `<span class="ok">answered</span> after falling back${trail ? ` (${esc(trail)})` : ''}` : `<span class="bad">${esc(r.error || 'failed')}</span>`;
      return `<tr><td class="mono">${esc(when(r.ts))}</td><td>${esc(r.model)}</td><td>${esc(r.endpoint || '–')}</td>
        <td>${esc(r.client)}</td><td class="wrap">${what}</td></tr>`;
    }).join('') || '<tr><td colspan="5" class="empty">Nothing failed or fell back in this range.</td></tr>';
  }
  $('#range').addEventListener('click', (ev) => {
    const b = ev.target.closest('button[data-range]');
    if (!b) return;
    range = b.dataset.range;
    $$('#range button').forEach((x) => x.setAttribute('aria-pressed', String(x === b)));
    renderRequests(true).catch((e) => banner(e.message));
  });
  let resizeT = 0;
  window.addEventListener('resize', () => {
    $$('.model-row').forEach(drawPipes);
    clearTimeout(resizeT);
    resizeT = setTimeout(() => { if (view === 'requests' && hist) drawCharts(); }, 150);
  });

  // ------------------------------------------------------------- test
  // Real requests from the browser, through the admin site's own test routes (same origin, no token).
  let testKind = 'chat', testBusy = false, testKey = '', clip = null, recorder = null, live = null, audioUrl = null;
  const canRecord = !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.MediaRecorder);

  function renderTest() {
    const flows = status.models.map((m) => m.name), eps = status.endpoints.map((e) => e.name);
    const key = JSON.stringify([flows, eps]);
    if (key !== testKey) {
      testKey = key;
      const sel = $('#test-target'), was = sel.value;
      sel.innerHTML = (flows.length ? `<optgroup label="Alias flows (what clients ask for)">${flows.map((n) => `<option value="m:${esc(n)}">${esc(n)}</option>`).join('')}</optgroup>` : '')
        + (eps.length ? `<optgroup label="One model, skipping the flow">${eps.map((n) => `<option value="e:${esc(n)}">${esc(n)}</option>`).join('')}</optgroup>` : '');
      if ([...sel.options].some((o) => o.value === was)) sel.value = was;
    }
    const none = !flows.length && !eps.length;
    $$('#view-test .test-pane button, #test-target').forEach((b) => { if (none) b.disabled = true; });
    $('#test-mic').hidden = canRecord || ['chat', 'speech', 'decision'].includes(testKind);
    if (!canRecord) { $('#test-record').disabled = true; $('#test-chat-talk').disabled = true; }
  }
  function testTarget() {
    const v = $('#test-target').value || '';
    return v.startsWith('e:') ? { endpoint: v.slice(2), model: '' } : { model: v.slice(2) };
  }
  function testUrl(kind) {
    const t = testTarget(), q = new URLSearchParams();
    if (t.endpoint) q.set('endpoint', t.endpoint);
    else if (kind === 'realtime') q.set('model', t.model);
    const s = q.toString();
    return `/api/test/${kind}${s ? '?' + s : ''}`;
  }
  function testOut(html, append = false) {
    const o = $('#test-out');
    o.hidden = false;
    if (append) o.insertAdjacentHTML('beforeend', html); else o.innerHTML = html;
    o.scrollTop = o.scrollHeight;
  }
  function testError(msg) {
    const p = $('#test-error');
    p.hidden = !msg;
    p.textContent = msg || '';
  }
  function testReset() {
    testError('');
    $('#test-out').hidden = true;
    $('#test-out').innerHTML = '';
    $('#test-audio').hidden = true;
    $('#test-meta').innerHTML = '';
  }
  function upstreamError(text, code) {
    try {
      const j = JSON.parse(text);
      const e = j.error;
      return (e && (e.message || e)) || j.message || `HTTP ${code}`;
    } catch (_) { return text.slice(0, 300) || `HTTP ${code}`; }
  }
  async function testMeta() {
    // the newest request llmanifold recorded for this page: who served it, how fast, what it cost
    await new Promise((r) => setTimeout(r, 250));
    const rows = await api('/api/requests?limit=5').catch(() => []);
    const r = rows.find((x) => x.client === 'admin test');
    if (!r) return;
    const bits = [r.endpoint ? `served by <b>${esc(r.endpoint)}</b>` : 'no model served it', esc(r.kind || 'chat')];
    if (r.ttft_ms != null) bits.push(`first reply ${secs(r.ttft_ms)}`);
    bits.push(`total ${secs(r.duration_ms)}`);
    if (r.tokens_in || r.tokens_out) bits.push(`${num(r.tokens_in)} in / ${num(r.tokens_out)} out tokens`);
    if (r.fallback) bits.push('after a fallback');
    $('#test-meta').innerHTML = bits.join(' · ') + (r.ok ? '' : ` <span class="bad">· ${esc(r.error || 'failed')}</span>`);
  }
  async function testRun(fn) {
    if (testBusy) return;
    testBusy = true;
    testReset();
    $$('#view-test .test-pane:not([data-pane=realtime]) button').forEach((b) => (b.disabled = true));
    try { await fn(); } catch (e) { testError(e.message); }
    testBusy = false;
    $$('#view-test .test-pane:not([data-pane=realtime]) button').forEach((b) => (b.disabled = false));
    if (!canRecord) { $('#test-record').disabled = true; $('#test-chat-talk').disabled = true; }
    testMeta().catch(() => {});
  }

  // ---- audio helpers: everything a model is sent is 16-bit mono PCM, as a WAV file or raw
  async function toPcm(blob, rate) {
    const ctx = new AudioContext();
    let buf;
    try { buf = await ctx.decodeAudioData(await blob.arrayBuffer()); } finally { ctx.close(); }
    const off = new OfflineAudioContext(1, Math.max(1, Math.ceil(buf.duration * rate)), rate);
    const src = off.createBufferSource();
    src.buffer = buf;
    src.connect(off.destination);
    src.start();
    const f = (await off.startRendering()).getChannelData(0);
    const out = new Int16Array(f.length);
    for (let i = 0; i < f.length; i++) out[i] = Math.max(-1, Math.min(1, f[i])) * 32767;
    return out;
  }
  function wavBlob(pcm, rate) {
    const head = new DataView(new ArrayBuffer(44)), n = pcm.byteLength;
    const tag = (at, s) => [...s].forEach((c, i) => head.setUint8(at + i, c.charCodeAt(0)));
    tag(0, 'RIFF'); head.setUint32(4, 36 + n, true); tag(8, 'WAVEfmt ');
    head.setUint32(16, 16, true); head.setUint16(20, 1, true); head.setUint16(22, 1, true);
    head.setUint32(24, rate, true); head.setUint32(28, rate * 2, true); head.setUint16(32, 2, true); head.setUint16(34, 16, true);
    tag(36, 'data'); head.setUint32(40, n, true);
    return new Blob([head, pcm], { type: 'audio/wav' });
  }
  async function record(btn, done) {
    if (recorder) { recorder.stop(); return; }
    let stream;
    try { stream = await navigator.mediaDevices.getUserMedia({ audio: true }); } catch (e) { testError('The microphone is not available: ' + e.message); return; }
    const chunks = [];
    recorder = new MediaRecorder(stream);
    recorder.ondataavailable = (e) => chunks.push(e.data);
    recorder.onstop = async () => {
      stream.getTracks().forEach((t) => t.stop());
      recorder = null;
      btn.textContent = btn.dataset.idle;
      try { await done(new Blob(chunks)); } catch (e) { testError(e.message); }
    };
    recorder.start();
    btn.textContent = 'Stop recording';
  }
  function play(blob) {
    if (audioUrl) URL.revokeObjectURL(audioUrl);
    audioUrl = URL.createObjectURL(blob);
    const a = $('#test-audio');
    a.src = audioUrl;
    a.hidden = false;
    a.play().catch(() => {});
  }

  // ---- chat: streamed, so a slow first token and the thinking are both visible
  async function b64(blob) {
    const bytes = new Uint8Array(await blob.arrayBuffer());
    let s = '';
    for (let i = 0; i < bytes.length; i += 0x8000) s += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
    return btoa(s);
  }
  async function testChat(said) {
    // `said`: a recorded clip to send in place of the typed message
    const spoken = $('#test-chat-spoken').checked;
    const content = said ? [{ type: 'input_audio', input_audio: { data: await b64(said), format: 'wav' } }] : $('#test-prompt').value;
    const req = { model: testTarget().model, stream: !spoken, messages: [{ role: 'user', content }] };
    if (spoken) Object.assign(req, { modalities: ['text', 'audio'], audio: { format: 'wav' } });
    const r = await fetch(testUrl('chat'), { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(req) });
    if (!r.ok) throw new Error(upstreamError(await r.text(), r.status));
    if (spoken) {
      const msg = (((await r.json()).choices || [])[0] || {}).message || {};
      const sound = msg.audio && msg.audio.data;
      testOut(esc(msg.content || (msg.audio && msg.audio.transcript) || '') || '<span class="think">(no words in the reply)</span>');
      if (sound) play(await (await fetch('data:audio/wav;base64,' + sound)).blob());
      else testOut('\n<span class="think">(the reply carried no speech: this model or chain does not speak)</span>', true);
      return;
    }
    const reader = r.body.getReader(), dec = new TextDecoder();
    let buf = '', think = '', text = '', failed = null;
    const draw = () => testOut((think ? `<span class="think">${esc(think)}</span>\n` : '') + esc(text));
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let i;
      while ((i = buf.indexOf('\n')) >= 0) {
        const line = buf.slice(0, i).trim();
        buf = buf.slice(i + 1);
        if (!line.startsWith('data:') || line.endsWith('[DONE]')) continue;
        let j;
        try { j = JSON.parse(line.slice(5)); } catch (_) { continue; }
        if (j.error) { failed = j.error.message || String(j.error); continue; }
        const d = (j.choices && j.choices[0] && j.choices[0].delta) || {};
        think += d.reasoning_content || '';
        text += d.content || '';
        draw();
      }
    }
    if (failed) throw new Error(failed);
    if (!text && !think) testOut('<span class="think">(an empty reply)</span>');
  }

  // ---- transcription: a file, or a clip recorded here
  async function testTranscribe() {
    const file = clip || $('#test-file').files[0];
    if (!file) throw new Error('Choose an audio file, or record one, first.');
    const form = new FormData();
    form.append('file', file, file.name || 'recording.wav');
    form.append('model', testTarget().model);
    const r = await fetch(testUrl('transcription'), { method: 'POST', body: form });
    const body = await r.text();
    if (!r.ok) throw new Error(upstreamError(body, r.status));
    let shown = body;
    try { const j = JSON.parse(body); shown = typeof j.text === 'string' ? j.text : JSON.stringify(j, null, 2); } catch (_) { /* plain text */ }
    testOut(esc(shown.trim()) || '<span class="think">(no words heard)</span>');
  }

  // ---- decisions: one typed question, and how likely each answer is
  async function testDecide() {
    const type = $('#test-qtype').value;
    const lines = $('#test-options').value.split('\n').map((l) => l.trim()).filter(Boolean);
    const q = { type, instructions: $('#test-question').value };
    if (type === 'score') q.criteria = lines;
    if (type === 'choice') {
      q.criteria = Object.fromEntries(lines.map((l) => {
        const i = l.indexOf(':');
        return i > 0 ? [l.slice(0, i).trim(), l.slice(i + 1).trim() || null] : [l, null];
      }));
    }
    const body = { model: testTarget().model, state: $('#test-state').value, questions: { q } };
    const r = await fetch(testUrl('decision'), { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    const text = await r.text();
    if (!r.ok) throw new Error(upstreamError(text, r.status));
    const j = JSON.parse(text);
    if (j.error) throw new Error(j.error.message || String(j.error));       // failed after a keepalive went out
    const a = j.answers.q, pct = (p) => `${Math.round(p * 100)}%`;
    const top = Math.max(...Object.values(a.probabilities));
    testOut(Object.entries(a.probabilities).map(([k, p]) => `<div class="odds${p === top ? ' best' : ''}">
        <span>${esc(a.legend ? `${k}: ${a.legend[k]}` : k)}</span><i><b style="width:${pct(p)}"></b></i><span>${a.confidence == null ? (p ? 'named' : '') : pct(p)}</span></div>`).join('')
      + `<div class="think">${a.type === 'score' ? `score ${esc(Number(a.score).toFixed(2))} · ` : ''}${a.confidence == null
        ? 'this model names an answer without saying how sure it is' : `confidence ${pct(a.confidence)}`}${a.unsure
        ? ' · less sure than this flow asks for' : ''}</div>`);
  }

  // ---- speech
  async function testSpeak() {
    const body = { model: testTarget().model, input: $('#test-say').value };
    if ($('#test-voice').value.trim()) body.voice = $('#test-voice').value.trim();
    if ($('#test-format').value) body.response_format = $('#test-format').value;
    const r = await fetch(testUrl('speech'), { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    if (!r.ok) throw new Error(upstreamError(await r.text(), r.status));
    const type = r.headers.get('Content-Type') || '';
    let blob = await r.blob();
    const size = blob.size;
    if (type.startsWith('audio/pcm') || type.startsWith('audio/l16')) {
      // raw samples: a browser needs a header to play them
      const rate = +((type.match(/rate=(\d+)/) || [])[1]) || 24000;
      const raw = await blob.arrayBuffer();
      const pcm = /float/.test(type) ? Int16Array.from(new Float32Array(raw), (v) => Math.max(-1, Math.min(1, v)) * 32767)
        : new Int16Array(raw.slice(0, raw.byteLength & ~1));
      blob = wavBlob(pcm, rate);
    }
    testOut(esc(`${type || 'no content type'}, ${num(size)} bytes`));
    play(blob);
  }

  // ---- live voice: one session over a WebSocket; talk in turns, hear and read the replies
  const LIVE_RATE = 24000;
  function liveButtons() {
    const on = !!live;
    $('#test-live').textContent = on ? 'End the session' : 'Start a session';
    $('#test-talk').disabled = !on || !canRecord;
    $('#test-type').disabled = $('#test-type-send').disabled = !on;
    $('#test-modes').disabled = on;
  }
  function liveEnd() {
    if (!live) return;
    const l = live;
    live = null;
    try { l.ws.close(); } catch (_) { /* already closed */ }
    l.ctx.close().catch(() => {});
    liveButtons();
    testMeta().catch(() => {});
  }
  function livePlay(b64) {
    const bin = atob(b64), pcm = new Int16Array(bin.length >> 1);
    for (let i = 0; i < pcm.length; i++) pcm[i] = (bin.charCodeAt(2 * i) | (bin.charCodeAt(2 * i + 1) << 8)) << 16 >> 16;
    if (!pcm.length) return;
    const buf = live.ctx.createBuffer(1, pcm.length, live.outRate);
    const ch = buf.getChannelData(0);
    for (let i = 0; i < pcm.length; i++) ch[i] = pcm[i] / 32768;
    const src = live.ctx.createBufferSource();
    src.buffer = buf;
    src.connect(live.ctx.destination);
    live.at = Math.max(live.at, live.ctx.currentTime + 0.05);
    src.start(live.at);
    live.at += buf.duration;
  }
  function liveStart() {
    testReset();
    const ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + testUrl('realtime'));
    live = { ws, ctx: new AudioContext(), at: 0, outRate: LIVE_RATE, heard: 0, open: false };
    liveButtons();
    testOut('<span class="think">connecting…</span>\n');
    ws.onopen = () => {
      live.open = true;
      const session = { type: 'realtime', audio: { input: { format: { type: 'audio/pcm', rate: LIVE_RATE } } } };
      if ($('#test-modes').value) session.output_modalities = $('#test-modes').value.split(',');
      ws.send(JSON.stringify({ type: 'session.update', session }));
    };
    ws.onmessage = (m) => {
      if (!live || live.ws !== ws || typeof m.data !== 'string') return;
      let ev;
      try { ev = JSON.parse(m.data); } catch (_) { return; }
      const t = ev.type || '';
      if (t === 'session.created' || t === 'session.updated') {
        const rate = ev.session && ev.session.audio && ev.session.audio.output && ev.session.audio.output.format && ev.session.audio.output.format.rate;
        if (rate) live.outRate = rate;
        if (t === 'session.created') testOut(`<span class="think">session open${ev.session && ev.session.model ? ' on ' + esc(ev.session.model) : ''}. ${canRecord ? 'Press Talk, speak, press it again.' : 'Type a message.'}</span>\n`);
      } else if (/(output_text|audio_transcript|\.text)\.delta$/.test(t)) testOut(esc(ev.delta || ''), true);
      else if (/audio\.delta$/.test(t)) { live.heard += 1; livePlay(ev.delta || ''); }
      else if (t === 'conversation.item.input_audio_transcription.completed') testOut(`<span class="you">you: ${esc(ev.transcript || '')}</span>\n`, true);
      else if (t === 'response.done') { testOut(live.heard ? ' <span class="think">(spoken)</span>\n' : '\n', true); live.heard = 0; }
      else if (t === 'error') testError((ev.error && ev.error.message) || 'the session reported an error');
    };
    ws.onclose = (e) => {
      if (live && live.ws === ws) {
        if (!live.open) testError('The session could not be opened. The model may not offer live sessions; see Requests for the reason.');
        else testOut(`<span class="think">session ended${e.reason ? ': ' + esc(e.reason) : ''}</span>\n`, true);
        liveEnd();
      }
    };
  }
  function liveSay(pcm) {
    if (!live) return;
    const bytes = new Uint8Array(pcm.buffer, pcm.byteOffset, pcm.byteLength), step = 9600;   // 200 ms a message
    for (let i = 0; i < bytes.length; i += step) {
      live.ws.send(JSON.stringify({ type: 'input_audio_buffer.append', audio: btoa(String.fromCharCode(...bytes.subarray(i, i + step))) }));
    }
    live.ws.send(JSON.stringify({ type: 'input_audio_buffer.commit' }));
    live.ws.send(JSON.stringify({ type: 'response.create' }));
    testOut(`<span class="you">you: (${(pcm.length / LIVE_RATE).toFixed(1)} s of speech)</span>\n`, true);
  }
  function liveType() {
    const text = $('#test-type').value.trim();
    if (!live || !text) return;
    live.ws.send(JSON.stringify({ type: 'conversation.item.create', item: { type: 'message', role: 'user', content: [{ type: 'input_text', text }] } }));
    live.ws.send(JSON.stringify({ type: 'response.create' }));
    testOut(`<span class="you">you: ${esc(text)}</span>\n`, true);
    $('#test-type').value = '';
  }

  $('#test-kinds').addEventListener('click', (ev) => {
    const b = ev.target.closest('button[data-kind]');
    if (!b) return;
    testKind = b.dataset.kind;
    $$('#test-kinds button').forEach((x) => x.setAttribute('aria-pressed', String(x === b)));
    $$('#view-test .test-pane').forEach((p) => (p.hidden = p.dataset.pane !== testKind));
    if (testKind !== 'realtime') liveEnd();
    testReset();
    renderTest();
  });
  $('#test-target').addEventListener('change', () => { liveEnd(); testReset(); });
  $('#test-chat').addEventListener('click', () => testRun(() => testChat()));
  $('#test-decide').addEventListener('click', () => testRun(testDecide));
  $('#test-qtype').addEventListener('change', (ev) => { $('#test-options').hidden = ev.target.value === 'noul'; });
  $('#test-chat-talk').addEventListener('click', (ev) => {
    testError('');
    record(ev.currentTarget, async (blob) => {
      const clipped = wavBlob(await toPcm(blob, 16000), 16000);
      await testRun(() => testChat(clipped));
    });
  });
  $('#test-transcribe').addEventListener('click', () => testRun(testTranscribe));
  $('#test-speak').addEventListener('click', () => testRun(testSpeak));
  $('#test-file').addEventListener('change', () => { clip = null; $('#test-clip').textContent = ''; });
  $('#test-record').addEventListener('click', (ev) => {
    testError('');
    record(ev.currentTarget, async (blob) => {
      const pcm = await toPcm(blob, 16000);
      clip = wavBlob(pcm, 16000);
      $('#test-file').value = '';
      $('#test-clip').textContent = `recorded ${(pcm.length / 16000).toFixed(1)} s`;
    });
  });
  $('#test-live').addEventListener('click', () => (live ? liveEnd() : liveStart()));
  $('#test-talk').addEventListener('click', (ev) => record(ev.currentTarget, async (blob) => liveSay(await toPcm(blob, LIVE_RATE))));
  $('#test-type-send').addEventListener('click', liveType);
  $('#test-type').addEventListener('keydown', (ev) => { if (ev.key === 'Enter') liveType(); });

  // ------------------------------------------------------------- models and tokens
  function epKind(spec) {
    const out = [];
    if (spec.steps) return '<span class="chip amber">chain</span>' + (spec.fallback ? ' <span class="chip">fallback only</span>' : '');
    out.push(spec.metered ? '<span class="chip warn">paid</span>' : '<span class="chip">local</span>');
    if (DECIDERS.includes(spec.dialect)) out.push('<span class="chip">decisions</span>');
    if (spec.dialect === 'whisper-cpp') out.push('<span class="chip">speech to text</span>');
    if (spec.fallback) out.push('<span class="chip">fallback only</span>');
    if (spec.dialect === 'anthropic') out.push('<span class="chip">anthropic api</span>');
    if (isCli(spec.dialect)) out.push(`<span class="chip">${CLI_LABEL[spec.dialect]}</span>`);
    return out.join(' ');
  }
  function signinCell(c) {
    return c && c.signed_in
      ? `ChatGPT${c.email ? ': ' + esc(c.email) : ''}${c.plan ? ' (' + esc(c.plan) + ')' : ''}${c.last_error ? '<div class="bad">' + esc(c.last_error) + '</div>' : ''}`
      : '<span class="bad">not signed in</span>';
  }
  function signinButtons(name, kind, c) {
    return c && c.signed_in
      ? `<button class="small ghost edit-only" data-signout="${esc(name)}" data-kind="${kind}">Sign out</button>`
      : `<button class="small edit-only" data-signin="${esc(name)}" data-kind="${kind}">Sign in</button>`;
  }
  async function renderAccess() {
    cfg = await api('/api/config');
    const live = Object.fromEntries(status.endpoints.map((e) => [e.name, e]));
    $('#providers tbody').innerHTML = Object.entries(cfg.providers || {}).map(([n, pv]) => `<tr>
        <td class="wrap"><b>${esc(n)}</b><div class="chain">${esc(where(pv))}</div></td>
        <td>${pv.metered ? '<span class="chip warn">paid</span>' : '<span class="chip">free</span>'}${pv.dialect === 'anthropic' ? ' <span class="chip">anthropic api</span>' : ''}${isCli(pv.dialect) ? ` <span class="chip">${CLI_LABEL[pv.dialect]}</span>` : ''}</td>
        <td class="mono">${pv.login === 'chatgpt' ? signinCell(pv.chatgpt) : pv.key_set ? 'set' : isCli(pv.dialect) ? 'the CLI’s' : '<span class="bad">missing</span>'}</td>
        <td class="mono">${pv.max_concurrency ? `${pv.inflight}/${pv.max_concurrency}` : `${pv.inflight} · no limit`}</td>
        <td class="chain wrap">${pv.endpoints.length ? esc(pv.endpoints.join(', ')) : 'none yet'}</td>
        <td class="actions">
          <button class="small edit-only" data-add-from="${esc(n)}">Add model</button>
          ${pv.login === 'chatgpt' ? signinButtons(n, 'providers', pv.chatgpt) : ''}
          <button class="small secondary edit-only" data-edit-provider="${esc(n)}">Edit</button>
          <button class="small ghost edit-only" data-delete-provider="${esc(n)}">Remove</button></td></tr>`).join('')
      || '<tr><td colspan="6" class="empty">No providers yet. Add one to use a paid API or a ChatGPT plan for several models with one key or sign-in.</td></tr>';
    $('#endpoints tbody').innerHTML = Object.entries(cfg.endpoints).map(([n, sp]) => {
      const e = live[n] || {};
      const st = e.name ? laneState(e) : 'unknown';
      return `<tr>
        <td class="wrap"><b>${esc(n)}</b><div class="chain">${e.sequence ? seqLines(e.sequence) : sp.provider ? 'from ' + esc(sp.provider) : esc(where(sp))}</div></td>
        <td class="mono">${sp.steps ? 'its steps’ flows' : esc(sp.model || 'client’s name')}</td>
        <td>${epKind(sp)}</td>
        <td><span class="state ${st}"><span class="st"></span>${st}</span></td>
        <td class="chain wrap">${sp.flows.length ? esc(sp.flows.join(', ')) : 'no flows'}</td>
        <td class="mono">${sp.provider ? `<span class="muted">${esc(sp.provider)}’s</span>`
          : sp.login === 'chatgpt' ? signinCell(sp.chatgpt)
          : sp.key_set ? 'set' : isCli(sp.dialect) ? 'the CLI’s' : sp.metered ? '<span class="bad">missing</span>' : '–'}</td>
        <td class="actions">
          ${e.draining ? `<button class="small" data-resume="${esc(n)}">Resume</button>` : `<button class="small secondary" data-pause="${esc(n)}">Pause</button>`}
          ${sp.login === 'chatgpt' && !sp.provider ? signinButtons(n, 'endpoints', sp.chatgpt) : ''}
          <button class="small secondary edit-only" data-edit-model="${esc(n)}">Edit</button>
          <button class="small ghost edit-only" data-delete-model="${esc(n)}">Remove</button></td></tr>`;
    }).join('') || '<tr><td colspan="7" class="empty">No models yet. Add one to start routing.</td></tr>';
    $('#models tbody').innerHTML = status.models.map((m) => `<tr>
      <td class="wrap"><b>${esc(m.name)}</b>${m.aliases.length ? `<div class="chain">also ${esc(m.aliases.join(', '))}</div>` : ''}</td>
      <td class="chain wrap"><b>${esc(m.pool.join(', ') || '–')}</b>${m.fallback.length ? ` then ${esc(m.fallback.join(', '))}` : ''}</td>
      <td class="chain wrap">${m.fallback.length ? esc(m.fallback_on.join(', ')) : '–'}</td>
      <td><span class="seg" role="group" aria-label="Access for ${esc(m.name)}">
        <button data-auth="${esc(m.name)}" data-mode="open" aria-pressed="${m.auth === 'open'}">Open</button>
        <button data-auth="${esc(m.name)}" data-mode="token" aria-pressed="${m.auth === 'token'}">Token</button>
      </span>${m.warning ? `<div class="chain bad">${esc(m.warning)}</div>` : ''}</td></tr>`).join('');
    const toks = await api('/api/tokens');
    $('#tokens tbody').innerHTML = toks.map((t) => `<tr>
      <td><b>${esc(t.label)}</b></td><td class="mono">${esc(t.prefix)}…</td><td class="mono">${esc(t.models.join(', '))}</td>
      <td>${t.background ? 'background' : 'interactive'}</td><td class="mono">${num(t.uses)}</td><td class="mono">${ago(t.last_used)}</td>
      <td><button class="small danger" data-revoke="${t.id}" data-label="${esc(t.label)}">Revoke</button></td></tr>`).join('')
      || '<tr><td colspan="7" class="empty">No tokens yet. Create one for each client that should reach token-only flows.</td></tr>';
  }

  // ------------------------------------------------------------- model dialog (add / edit)
  const PRESETS = {
    local: { name: '', url: 'http://127.0.0.1:8080', dialect: 'openai', model: '', max_concurrency: 1, probe: 'llamacpp', metered: false, fallback: false },
    whisper: { name: 'whisper', url: 'http://127.0.0.1:8080', dialect: 'whisper-cpp', model: '', max_concurrency: 1, probe: 'models', metered: false, fallback: false },
    decide: { name: 'decide', url: 'http://127.0.0.1:8000', dialect: 'decide', model: '', max_concurrency: 1, probe: 'models', metered: false, fallback: false },
    jev: { name: 'jev', url: 'https://api.typesafe.ai', dialect: 'systemone', model: '', max_concurrency: 4, probe: 'models', metered: true, fallback: false },
    deepseek: { name: 'deepseek', url: 'https://api.deepseek.com', dialect: 'openai', model: 'deepseek-chat', max_concurrency: 8, context: 131072, probe: 'models', metered: true, fallback: true, overflow_at: 5, first_token_timeout: 30 },
    anthropic: { name: 'anthropic', url: 'https://api.anthropic.com', dialect: 'anthropic', model: '', max_concurrency: 4, context: 200000, probe: 'none', metered: true, fallback: false },
    openai: { name: 'openai', url: 'https://api.openai.com', dialect: 'openai', model: '', max_concurrency: 8, probe: 'models', metered: true, fallback: false },
    codex: { name: 'codex', url: 'https://chatgpt.com/backend-api/codex', dialect: 'responses', login: 'chatgpt', model: 'gpt-5.5', max_concurrency: 4, context: '', probe: 'none', metered: true, fallback: true, overflow_at: 5 },
    openrouter: { name: 'openrouter', url: 'https://openrouter.ai/api', dialect: 'openai', model: '', max_concurrency: 8, probe: 'models', metered: true, fallback: false },
    'claude-code': { name: 'claude-haiku', url: '', dialect: 'claude-code', model: 'haiku', max_concurrency: 2, probe: 'none', metered: false, fallback: true },
    'codex-cli': { name: 'codex-cli', url: '', dialect: 'codex-cli', model: '', max_concurrency: 2, probe: 'none', metered: false, fallback: true },
    opencode: { name: 'opencode', url: '', dialect: 'opencode', model: '', max_concurrency: 2, probe: 'none', metered: false, fallback: true },
    other: { name: '', url: 'https://', dialect: 'openai', model: '', max_concurrency: 4, probe: 'models', metered: true, fallback: false },
  };
  let editing = null;
  function fillModelForm(v) {
    const f = $('#model-form');
    for (const k of ['name', 'url', 'dialect', 'login', 'model', 'max_concurrency', 'context', 'probe', 'overflow_at', 'first_token_timeout', 'reasoning_effort', 'service_tier', 'rate_limit']) {
      if (k in v) f.elements[k].value = v[k] ?? '';
    }
    if (String(f.elements.url.value).startsWith('cli://')) f.elements.url.value = '';
    for (const k of ['metered', 'fallback']) if (k in v) f.elements[k].checked = !!v[k];
    if ('voices' in v) f.elements.voices.value = Object.entries(v.voices || {}).map(([a, b]) => `${a}=${b}`).join(', ');
    syncLogin();
  }
  function syncLogin() {
    const f = $('#model-form'), via = f.elements.provider.value, resp = f.elements.dialect.value === 'responses';
    if (!resp) f.elements.login.value = '';
    const chatgpt = f.elements.login.value === 'chatgpt';
    const cli = isCli(f.elements.dialect.value);
    $$('.own-conn', f).forEach((el) => { el.hidden = !!via; });
    f.elements.url.required = !via && !cli;
    $('#from-hint').hidden = !via;
    // only an OpenAI-style engine can be asked to speak
    $('#voices-field').hidden = via ? (cfg.providers[via] || {}).dialect !== 'openai' : f.elements.dialect.value !== 'openai';
    if (via) return;
    $('#preset-field').hidden = !!editing;
    $('#url-field').hidden = cli;
    $('#cli-hint').hidden = !cli;
    $('#login-field').hidden = !resp;
    $('#login-hint').hidden = !chatgpt;
    $('#key-field').hidden = chatgpt || (cli && f.elements.dialect.value !== 'claude-code');
    f.elements.key.placeholder = cli ? 'optional: a claude setup-token token' : 'sk-…';
    $('.clear-key', f).hidden = !(editing && cfg && cfg.endpoints[editing] && cfg.endpoints[editing].key === 'file');
  }
  $('#model-form').elements.provider.addEventListener('change', () => {
    syncLogin();
    offerModels([]);
    listProviderModels();
  });
  function listProviderModels() {
    const f = $('#model-form'), via = f.elements.provider.value;
    if (!via) return;
    api(`/api/providers/${enc(via)}/models`)
      .then((r) => { if (r.ok && f.elements.provider.value === via) offerModels(r.models); }).catch(() => {});
  }
  $('#model-form').elements.dialect.addEventListener('change', syncLogin);
  $('#model-form').elements.login.addEventListener('change', syncLogin);
  async function openModelDialog(name, from) {
    const f = $('#model-form');
    f.reset();
    cfg = await api('/api/config');
    f.elements.provider.innerHTML = '<option value="">Its own address (an engine, or an API used only here)</option>'
      + Object.keys(cfg.providers || {}).map((p) => `<option value="${esc(p)}">${esc(p)} (provider)</option>`).join('');
    formError(f, '');
    $('#test-result').textContent = '';
    offerModels([]);
    editing = name || null;
    $('#model-title').textContent = name ? `Edit ${name}` : 'Add a model';
    $('#model-save').textContent = name ? 'Save changes' : 'Add model';
    f.elements.name.readOnly = !!name;
    if (name) {
      const sp = cfg.endpoints[name];
      f.elements.provider.value = sp.provider || '';
      fillModelForm({ name, ...sp, context: sp.context || '', overflow_at: sp.overflow_at || '', login: sp.login || '',
        first_token_timeout: sp.first_token_timeout || '', reasoning_effort: sp.reasoning_effort || '',
        service_tier: sp.service_tier || '', rate_limit: sp.rate_limit || '' });
      f.elements.key.placeholder = sp.key_set ? 'saved; leave blank to keep it' : 'sk-…';
    } else {
      fillModelForm({ overflow_at: '', login: '', first_token_timeout: '', reasoning_effort: '', service_tier: '', rate_limit: '', voices: {}, ...PRESETS.local });
      f.elements.key.placeholder = 'sk-…';
      if (from) {
        const pv = cfg.providers[from];
        f.elements.provider.value = from;
        fillModelForm({ name: '', model: '', fallback: pv.metered, max_concurrency: pv.max_concurrency || 4, probe: pv.probe });
      }
    }
    syncLogin();
    $('#model-dialog').showModal();
    if (f.elements.provider.value) listProviderModels();
    else if (name) {   // a saved model: list what its API offers straight away, so the name can be picked
      post('/api/test-endpoint', { url: f.elements.url.value, dialect: f.elements.dialect.value, key: '', name,
        login: f.elements.login.value || null })
        .then((r) => { if (r.ok && editing === name) offerModels(r.models); }).catch(() => {});
    }
  }
  function offerModels(models) {
    const pick = $('#model-pick'), cur = $('#model-form').elements.model.value;
    pick.hidden = !models.length;
    pick.innerHTML = '<option value="">Pick from the models this API offers…</option>'
      + models.map((m) => `<option value="${esc(m)}" ${m === cur ? 'selected' : ''}>${esc(m)}</option>`).join('');
  }
  $('#model-pick').addEventListener('change', (ev) => {
    if (ev.target.value) $('#model-form').elements.model.value = ev.target.value;
  });
  $('#model-form').elements.preset.addEventListener('change', (ev) => {
    if (!editing) fillModelForm({ context: '', overflow_at: '', login: '', first_token_timeout: '', reasoning_effort: '', service_tier: '', rate_limit: '', ...PRESETS[ev.target.value] });
  });
  $('#test-model').addEventListener('click', async () => {
    const f = $('#model-form'), out = $('#test-result');
    out.className = 'muted small';
    out.textContent = 'Testing…';
    try {
      const r = await post('/api/test-endpoint', { url: f.elements.url.value || 'x', dialect: f.elements.dialect.value,
        key: f.elements.key.value, name: editing, login: f.elements.login.value || null,
        provider: f.elements.provider.value || null });
      if (r.ok) {
        out.className = 'small ok';
        out.textContent = `Connected in ${r.ms} ms. ${r.models.length ? `It offers ${r.models.length} model${r.models.length === 1 ? '' : 's'}; pick one below.` : 'It didn’t list any models.'}`;
        offerModels(r.models);
        if (!f.elements.model.value && r.models.length === 1) f.elements.model.value = r.models[0];
      } else {
        out.className = 'small bad';
        out.textContent = `Couldn’t connect: ${r.error}`;
      }
    } catch (e) { out.className = 'small bad'; out.textContent = e.message; }
  });
  $('#model-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const f = ev.target, el = f.elements, via = el.provider.value || null;
    const body = {
      url: el.url.value.trim(), dialect: el.dialect.value, model: el.model.value.trim() || null,
      max_concurrency: Number(el.max_concurrency.value) || 1, context: el.context.value ? Number(el.context.value) : null,
      probe: el.probe.value, metered: el.metered.checked, fallback: el.fallback.checked,
      overflow_at: el.overflow_at.value ? Number(el.overflow_at.value) : null,
      login: el.login.value || null,
      first_token_timeout: el.first_token_timeout.value ? Number(el.first_token_timeout.value) : null,
      reasoning_effort: el.reasoning_effort.value || null, service_tier: el.service_tier.value.trim() || null,
      rate_limit: el.rate_limit.value ? Number(el.rate_limit.value) : null,
    };
    if (!$('#voices-field').hidden) {
      body.voices = {};
      for (const pair of el.voices.value.split(',')) {
        const [from, to] = pair.split('=').map((x) => x.trim());
        if (!from && !to) continue;
        if (!from || !to) { formError(f, `Voice names are written as asked=own, e.g. alloy=female; “${pair.trim()}” is not.`); return; }
        body.voices[from] = to;
      }
    }
    if (via) {     // the connection, health check and cost come from the provider
      for (const k of ['url', 'dialect', 'login', 'probe', 'metered']) delete body[k];
      body.provider = via;
    } else {
      body.provider = null;
      if (el.key.value.trim()) body.key = el.key.value.trim();
      if (editing && el.clear_key.checked) body.clear_key = true;
    }
    try {
      const name = editing || el.name.value.trim();
      if (editing) await post(`/api/endpoints/${enc(editing)}`, body, 'PUT');
      else await post('/api/endpoints', { name, ...body });
      $('#model-dialog').close();
      await tick();
      if (body.login === 'chatgpt') {
        const st = await api(`/api/endpoints/${enc(name)}/chatgpt`).catch(() => null);
        if (st && !st.signed_in) await openSignin(name, 'endpoints');
      }
    } catch (e) { formError(f, e.message); }
  });

  // ------------------------------------------------------------- provider dialog (add / edit)
  const PV_PRESETS = {
    codex: { name: 'codex', url: 'https://chatgpt.com/backend-api/codex', dialect: 'responses', login: 'chatgpt', probe: 'none', metered: true },
    deepseek: { name: 'deepseek', url: 'https://api.deepseek.com', dialect: 'openai', login: '', probe: 'models', metered: true },
    anthropic: { name: 'anthropic', url: 'https://api.anthropic.com', dialect: 'anthropic', login: '', probe: 'none', metered: true },
    openai: { name: 'openai', url: 'https://api.openai.com', dialect: 'openai', login: '', probe: 'models', metered: true },
    openrouter: { name: 'openrouter', url: 'https://openrouter.ai/api', dialect: 'openai', login: '', probe: 'models', metered: true },
    'claude-code': { name: 'claude', url: '', dialect: 'claude-code', login: '', probe: 'none', metered: false, max_concurrency: 3 },
    'codex-cli': { name: 'codex-cli', url: '', dialect: 'codex-cli', login: '', probe: 'none', metered: false, max_concurrency: 3 },
    opencode: { name: 'opencode', url: '', dialect: 'opencode', login: '', probe: 'none', metered: false, max_concurrency: 3 },
    other: { name: '', url: 'https://', dialect: 'openai', login: '', probe: 'models', metered: true },
  };
  let editingProvider = null;
  function fillProviderForm(v) {
    const f = $('#provider-form');
    for (const k of ['name', 'url', 'dialect', 'login', 'max_concurrency', 'probe']) if (k in v) f.elements[k].value = v[k] ?? '';
    if (String(f.elements.url.value).startsWith('cli://')) f.elements.url.value = '';
    if ('metered' in v) f.elements.metered.checked = !!v.metered;
    syncProviderLogin();
  }
  function syncProviderLogin() {
    const f = $('#provider-form'), resp = f.elements.dialect.value === 'responses';
    if (!resp) f.elements.login.value = '';
    const chatgpt = f.elements.login.value === 'chatgpt', cli = isCli(f.elements.dialect.value);
    f.elements.url.required = !cli;
    $('#pv-url-field').hidden = cli;
    $('#pv-cli-hint').hidden = !cli;
    $('#pv-login-field').hidden = !resp;
    $('#pv-login-hint').hidden = !chatgpt;
    $('#pv-key-field').hidden = chatgpt || (cli && f.elements.dialect.value !== 'claude-code');
    f.elements.key.placeholder = cli ? 'optional: a claude setup-token token' : 'sk-…';
  }
  $('#provider-form').elements.dialect.addEventListener('change', syncProviderLogin);
  $('#provider-form').elements.login.addEventListener('change', syncProviderLogin);
  $('#provider-form').elements.preset.addEventListener('change', (ev) => {
    if (!editingProvider) fillProviderForm({ max_concurrency: '', ...PV_PRESETS[ev.target.value] });
  });
  async function openProviderDialog(name) {
    const f = $('#provider-form');
    f.reset();
    formError(f, '');
    $('#pv-test-result').textContent = '';
    editingProvider = name || null;
    $('#provider-title').textContent = name ? `Edit ${name}` : 'Add a provider';
    $('#provider-save').textContent = name ? 'Save changes' : 'Add provider';
    $('#pv-preset-field').hidden = !!name;
    f.elements.name.readOnly = !!name;
    $('.pv-clear-key', f).hidden = true;
    if (name) {
      cfg = await api('/api/config');
      const pv = cfg.providers[name];
      fillProviderForm({ name, ...pv, login: pv.login || '', max_concurrency: pv.max_concurrency || '' });
      f.elements.key.placeholder = pv.key_set ? 'saved; leave blank to keep it' : 'sk-…';
      $('.pv-clear-key', f).hidden = pv.key !== 'file';
    } else {
      fillProviderForm({ max_concurrency: '', ...PV_PRESETS.codex });
      f.elements.key.placeholder = 'sk-…';
    }
    $('#provider-dialog').showModal();
  }
  $('#test-provider').addEventListener('click', async () => {
    const f = $('#provider-form'), out = $('#pv-test-result');
    out.className = 'muted small';
    out.textContent = 'Testing…';
    try {
      const r = await post('/api/test-endpoint', { url: f.elements.url.value, dialect: f.elements.dialect.value,
        key: f.elements.key.value, name: editingProvider, login: f.elements.login.value || null, provider_form: true });
      out.className = r.ok ? 'small ok' : 'small bad';
      out.textContent = r.ok
        ? `Connected in ${r.ms} ms. ${r.models.length ? `It offers ${r.models.length} model${r.models.length === 1 ? '' : 's'}.` : 'It didn’t list any models.'}`
        : `Couldn’t connect: ${r.error}`;
    } catch (e) { out.className = 'small bad'; out.textContent = e.message; }
  });
  $('#provider-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const f = ev.target, el = f.elements;
    const body = {
      url: el.url.value.trim(), dialect: el.dialect.value, login: el.login.value || null,
      max_concurrency: el.max_concurrency.value ? Number(el.max_concurrency.value) : null,
      probe: el.probe.value, metered: el.metered.checked,
    };
    if (el.key.value.trim() && !body.login) body.key = el.key.value.trim();
    if (editingProvider && el.clear_key.checked) body.clear_key = true;
    try {
      const name = editingProvider || el.name.value.trim();
      if (editingProvider) await post(`/api/providers/${enc(editingProvider)}`, body, 'PUT');
      else await post('/api/providers', { name, ...body });
      $('#provider-dialog').close();
      await tick();
      if (body.login === 'chatgpt') {
        const st = await api(`/api/providers/${enc(name)}/chatgpt`).catch(() => null);
        if (st && !st.signed_in) await openSignin(name, 'providers');
      }
    } catch (e) { formError(f, e.message); }
  });
  $('#add-provider').addEventListener('click', () => openProviderDialog(null).catch((e) => banner(e.message)));

  // ------------------------------------------------------------- flow dialogs
  function openMemberDialog(flow) {
    const f = $('#member-form');
    f.reset();
    formError(f, '');
    $('#member-flow').textContent = flow;
    f.dataset.flow = flow;
    const m = status.models.find((x) => x.name === flow);
    const have = new Set([...m.pool, ...m.fallback]);
    const opts = status.endpoints.filter((e) => !have.has(e.name));
    f.elements.endpoint.innerHTML = opts.map((e) => `<option value="${esc(e.name)}" data-fb="${e.fallback ? 1 : 0}" data-paid="${e.metered ? 1 : 0}">${esc(e.name)}${e.metered ? ' (paid)' : ''}${e.fallback ? ' (fallback only)' : ''}</option>`).join('');
    if (!opts.length) { formError(f, 'Every model is already in this flow. Add a new one under Models and tokens.'); }
    syncRole();
    $('#member-dialog').showModal();
  }
  function syncRole() {
    const f = $('#member-form'), o = f.elements.endpoint.selectedOptions[0];
    const fbOnly = o && o.dataset.fb === '1';
    f.elements.role[0].disabled = fbOnly;
    f.elements.role.value = fbOnly || (o && o.dataset.paid === '1') ? 'fallback' : 'pool';
  }
  $('#member-form').elements.endpoint.addEventListener('change', syncRole);
  $('#member-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const f = ev.target;
    try {
      await post(`/api/flows/${enc(f.dataset.flow)}/members`, { endpoint: f.elements.endpoint.value, role: f.elements.role.value });
      $('#member-dialog').close();
      await tick();
    } catch (e) { formError(f, e.message); }
  });

  function openFlowDialog() {
    const f = $('#flow-form');
    f.reset();
    formError(f, '');
    $('#flow-members').innerHTML = status.endpoints.map((e) => `<div class="pick-row" data-ep="${esc(e.name)}">
      <span>${esc(e.name)}<small>${e.metered ? 'paid' : 'local'}${e.fallback ? ' · fallback only' : ''}</small></span>
      <span class="seg" role="group" aria-label="Use ${esc(e.name)}">
        <button type="button" data-use="" aria-pressed="true">Not used</button>
        <button type="button" data-use="pool" aria-pressed="false" ${e.fallback ? 'disabled' : ''}>Shares load</button>
        <button type="button" data-use="fallback" aria-pressed="false">Fallback</button>
      </span></div>`).join('') || '<div class="empty">Add a model under Models and tokens first.</div>';
    $('#flow-dialog').showModal();
  }
  $('#flow-members').addEventListener('click', (ev) => {
    const b = ev.target.closest('button[data-use]');
    if (!b) return;
    $$('button', b.parentElement).forEach((x) => x.setAttribute('aria-pressed', String(x === b)));
  });
  $('#flow-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const f = ev.target, pool = [], fallback = [];
    $$('.pick-row', f).forEach((row) => {
      const use = $('button[aria-pressed="true"]', row).dataset.use;
      if (use === 'pool') pool.push(row.dataset.ep);
      if (use === 'fallback') fallback.push(row.dataset.ep);
    });
    if (!pool.length && !fallback.length) { formError(f, 'Pick at least one model for this flow.'); return; }
    try {
      await post('/api/flows', { name: f.elements.name.value.trim(), aliases: f.elements.aliases.value, pool, fallback });
      $('#flow-dialog').close();
      await tick();
    } catch (e) { formError(f, e.message); }
  });
  $('#new-flow').addEventListener('click', openFlowDialog);

  // ------------------------------------------------------------- ChatGPT sign-in
  let signinTimer = 0;
  async function openSignin(name, kind = 'endpoints') {
    const dlg = $('#signin-dialog'), box = $('.signin', dlg), base = `/api/${kind}/${enc(name)}/chatgpt`;
    $('#signin-model').textContent = name;
    $('#signin-json').value = '';
    formError(box, '');
    dlg.dataset.name = name;
    dlg.dataset.base = base;
    $('#signin-body').innerHTML = '<p class="muted">Asking OpenAI for a sign-in code…</p>';
    dlg.showModal();
    try {
      const p = await post(`${base}/start`);
      $('#signin-body').innerHTML = `<ol class="steps">
        <li>Open <a href="${esc(p.url)}" target="_blank" rel="noopener">${esc(p.url.replace(/^https:\/\//, ''))}</a> and sign in to the ChatGPT account whose plan should serve requests.</li>
        <li>Enter this code: <code class="user-code">${esc(p.user_code)}</code></li></ol>
        <p class="muted small" id="signin-state">Waiting for you to approve it (the code lasts 15 minutes)…</p>`;
    } catch (e) {
      $('#signin-body').innerHTML = '';
      formError(box, e.message + ' You can paste a Codex auth.json below instead.');
      $('details.import', dlg).open = true;
    }
    clearInterval(signinTimer);
    signinTimer = setInterval(async () => {
      if (!dlg.open) { clearInterval(signinTimer); return; }
      const st = await api(base).catch(() => null);
      if (!st) return;
      if (st.signed_in && (!st.pending || st.pending.state === 'done')) {
        clearInterval(signinTimer);
        $('#signin-body').innerHTML = `<p class="ok">Signed in${st.email ? ' as <b>' + esc(st.email) + '</b>' : ''}${st.plan ? ' (' + esc(st.plan) + ' plan)' : ''}. ${esc(name)} can serve requests now.</p>`;
        $('details.import', dlg).open = false;
        tick();
      } else if (st.pending && (st.pending.state === 'error' || st.pending.state === 'expired')) {
        clearInterval(signinTimer);
        formError(box, st.pending.error || 'Sign-in didn’t finish. Close this and try again.');
      }
    }, 2000);
  }
  $('#signin-import').addEventListener('click', async () => {
    const dlg = $('#signin-dialog'), box = $('.signin', dlg), name = dlg.dataset.name;
    try {
      const st = await post(`${dlg.dataset.base}/import`, { auth_json: $('#signin-json').value });
      clearInterval(signinTimer);
      formError(box, '');
      $('#signin-json').value = '';
      $('#signin-body').innerHTML = `<p class="ok">Signed in${st.email ? ' as <b>' + esc(st.email) + '</b>' : ''}. ${esc(name)} can serve requests now.</p>`;
      $('details.import', dlg).open = false;
      tick();
    } catch (e) { formError(box, e.message); }
  });

  async function openLimitsDialog(flow, name, fallback) {
    const f = $('#limits-form');
    f.reset();
    formError(f, '');
    cfg = await api('/api/config');
    const sp = cfg.endpoints[name] || {}, lim = ((status.models.find((m) => m.name === flow) || {}).limits || {})[name] || {};
    $('#limits-flow').textContent = flow;
    $('#limits-model').textContent = name;
    f.dataset.flow = flow;
    f.dataset.model = name;
    const dflt = { max_concurrency: sp.max_concurrency, rate_limit: sp.rate_limit || 'no limit',
      first_token_timeout: sp.first_token_timeout || (cfg.flows[flow] || {}).first_token_timeout || 300,
      overflow_at: sp.overflow_at || 'only when the pool fails' };
    for (const k of Object.keys(dflt)) {
      f.elements[k].value = lim[k] ?? '';
      f.elements[k].placeholder = `model's: ${dflt[k]}`;
    }
    $('#limits-overflow').hidden = !fallback;
    $('#limits-dialog').showModal();
  }
  $('#limits-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const f = ev.target, el = f.elements, body = {};
    for (const k of ['max_concurrency', 'rate_limit', 'first_token_timeout', 'overflow_at']) body[k] = el[k].value ? Number(el[k].value) : null;
    try {
      await post(`/api/flows/${enc(f.dataset.flow)}/members/${enc(f.dataset.model)}/limits`, body, 'PUT');
      $('#limits-dialog').close();
      await tick();
    } catch (e) { formError(f, e.message); }
  });

  async function openSettingsDialog(flow) {
    const f = $('#settings-form');
    f.reset();
    formError(f, '');
    cfg = await api('/api/config');
    const m = cfg.flows[flow];
    $('#settings-flow').textContent = flow;
    f.dataset.flow = flow;
    f.elements.name.value = flow;
    f.elements.aliases.value = (m.aliases || []).join(', ');
    f.elements.default.checked = !!(status.models.find((x) => x.name === flow) || {}).default;
    $('#keep-old-name').hidden = true;
    f.elements.queue_timeout.value = m.queue_timeout;
    f.elements.background_max_lanes.value = m.background_max_lanes ?? '';
    f.elements.min_confidence.value = m.min_confidence ?? '';
    f.elements.allow_metered_unauthenticated.checked = !!m.allow_metered_unauthenticated;
    $('#settings-dialog').showModal();
  }
  $('#settings-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const f = ev.target, el = f.elements, old = f.dataset.flow, name = el.name.value.trim();
    const aliases = el.aliases.value.split(',').map((a) => a.trim()).filter((a) => a && a !== name);
    if (name !== old && el.keep_old.checked && !aliases.includes(old)) aliases.push(old);
    try {
      await post(`/api/flows/${enc(old)}`, {
        name, aliases, default: el.default.checked,
        queue_timeout: Number(el.queue_timeout.value) || 120,
        background_max_lanes: el.background_max_lanes.value ? Number(el.background_max_lanes.value) : null,
        min_confidence: el.min_confidence.value ? Number(el.min_confidence.value) : null,
        allow_metered_unauthenticated: el.allow_metered_unauthenticated.checked,
      }, 'PUT');
      $('#settings-dialog').close();
      await tick();
    } catch (e) { formError(f, e.message); }
  });
  $('#settings-form').elements.name.addEventListener('input', (ev) => {
    $('#keep-old-name').hidden = ev.target.value.trim() === ev.target.form.dataset.flow;
  });
  $('#add-model').addEventListener('click', () => openModelDialog(null).catch((e) => banner(e.message)));

  // ------------------------------------------------------------- chain dialog (add / edit)
  // A chain is a model whose work is done by other flows, one step each.
  const STEP = {
    transcribe: { title: 'Speech to text', flow: 'Transcribe with', opts: [['language', 'Language', 'e.g. en; blank: detect it'], ['prompt', 'Words to expect', 'names and terms, optional']] },
    decide: { title: 'Let a model pick who answers', flow: 'The model that picks', opts: [['prompt', 'Guidance for picking', 'optional, e.g. Prefer the quick one when unsure.']] },
    chat: { title: 'Answer', flow: 'Answer with', opts: [['system', 'Instruction for this step', 'optional']] },
    speak: { title: 'Text to speech', flow: 'Speak with', opts: [['voice', 'Voice', 'when the client names none'], ['format', 'Format', 'when the client names none, e.g. wav']] },
  };
  let chainSteps = [], chainEditing = null;
  const CHAIN_TEMPLATES = {
    voice: ['transcribe', 'chat', 'speak'], pick: ['decide'], voicepick: ['transcribe', 'decide', 'speak'],
  };
  const newStep = (verb, routes) => ({ verb, flow: '', options: {}, routes: verb === 'decide' ? routes || [{ label: '', to: '', when: '' }, { label: '', to: '', when: '' }] : [] });
  const flowSelect = (attr, cur) => {
    const opt = (v, text) => `<option value="${esc(v)}" ${v === cur ? 'selected' : ''}>${esc(text)}</option>`;
    const names = status.models.map((m) => m.name);
    const flows = status.models.map((m) => opt(m.name, `${m.name} (${[...m.pool, ...m.fallback].join(', ') || 'no models'})`));
    if (cur && !cur.startsWith('+') && !names.includes(cur)) flows.unshift(opt(cur, cur));
    // a model whose name no flow answers to yet can be picked as it is
    const models = status.endpoints.filter((e) => !e.steps && !flowByName(e.name)).map((e) => opt('+' + e.name, e.name));
    return `<select ${attr} required><option value="">Pick who does it…</option>
      ${flows.length ? `<optgroup label="Flows (and their models)">${flows.join('')}</optgroup>` : ''}
      ${models.length ? `<optgroup label="Models (makes a flow of the same name)">${models.join('')}</optgroup>` : ''}</select>`;
  };
  function drawChainPreview() {
    $('#chain-preview-field').hidden = !chainSteps.length;
    $('#chain-preview').innerHTML = !chainSteps.length ? '' : seqHtml({ name: 'this chain', inflight: 0, sequence: chainSteps.map((s) => ({
      verb: s.verb, flow: s.flow,
      routes: s.verb === 'decide' ? s.routes.map((r, i) => ({ label: r.label || '?', to: r.to, when: r.when, default: !i })) : null })) });
  }
  function chainFromConfig(raw) {
    return (raw || []).map((s) => {
      const verb = Object.keys(STEP).find((v) => v in s);
      const step = { verb, flow: s[verb], options: {}, routes: [] };
      for (const [k] of STEP[verb].opts) if (s[k] != null) step.options[k] = String(s[k]);
      if (verb === 'decide') {
        step.routes = Object.entries(s.routes || {}).map(([label, r]) => (typeof r === 'string' ? { label, to: r, when: '' } : { label, to: r.to, when: r.when || '' }));
        // the first route is the one used when the answer names none
        const i = step.routes.findIndex((r) => r.label === s.default);
        if (i > 0) step.routes.unshift(...step.routes.splice(i, 1));
      }
      return step;
    });
  }
  function chainToConfig() {
    return chainSteps.map((s) => {
      const name = (flow) => flow.replace(/^\+/, '');
      const out = { [s.verb]: name(s.flow) };
      if (s.verb === 'decide') {
        out.routes = {};
        for (const r of s.routes) out.routes[r.label.trim()] = r.when.trim() ? { to: name(r.to), when: r.when.trim() } : name(r.to);
      }
      for (const [k, v] of Object.entries(s.options)) if (String(v).trim()) out[k] = String(v).trim();
      return out;
    });
  }
  function renderChain() {
    $('#chain-steps').innerHTML = chainSteps.map((s, i) => {
      const def = STEP[s.verb];
      const routes = s.verb !== 'decide' ? '' : `<div class="field"><span>Choices <span class="opt">a short label, the flow it goes to, and when to pick it. The first is used when the model's answer names none.</span></span>
          ${s.routes.map((r, j) => `<div class="chain-route" data-route="${j}">
            <input data-r="label" value="${esc(r.label)}" placeholder="label, e.g. code" required pattern="[A-Za-z0-9][A-Za-z0-9_\\-]*" aria-label="Label">
            ${flowSelect('data-r="to" aria-label="Goes to"', r.to)}
            <input data-r="when" value="${esc(r.when)}" placeholder="when to pick it, e.g. programming work" aria-label="When to pick it">
            <button type="button" class="small icon" data-del-route="${j}" aria-label="Remove this choice" ${s.routes.length < 2 ? 'disabled' : ''}>✕</button></div>`).join('')}
          <div><button type="button" class="small secondary" data-add-route>Add a choice</button></div></div>`;
      return `<div class="chain-step" data-step="${i}">
        <header><b>${i + 1}. ${def.title}</b><span>
          ${s.verb === 'chat' || s.verb === 'decide' ? `<button type="button" class="small icon" data-up-step aria-label="Move this step up" ${i && ['chat', 'decide'].includes(chainSteps[i - 1].verb) ? '' : 'disabled'}>↑</button>` : ''}
          <button type="button" class="small icon" data-del-step aria-label="Remove this step">✕</button></span></header>
        <label class="field">${def.flow} ${flowSelect('data-s="flow"', s.flow)}</label>
        ${routes}
        <div class="${def.opts.length > 1 ? 'row2' : ''}">${def.opts.map(([k, label, hint]) => `<label class="field">${label} <span class="opt">${hint}</span>
          <input data-o="${k}" value="${esc(s.options[k] || '')}"></label>`).join('')}</div></div>`;
    }).join('');
    const has = (v) => chainSteps.some((s) => s.verb === v);
    $('[data-add-step=transcribe]').disabled = has('transcribe');
    $('[data-add-step=speak]').disabled = has('speak');
    $('#chain-templates').hidden = !!(chainEditing || chainSteps.length);
    drawChainPreview();
  }
  $('#chain-steps').addEventListener('input', (ev) => {
    const el = ev.target, box = el.closest('.chain-step');
    if (!box) return;
    const s = chainSteps[+box.dataset.step], row = el.closest('.chain-route');
    if (row && el.dataset.r) s.routes[+row.dataset.route][el.dataset.r] = el.value;
    else if (el.dataset.s) s[el.dataset.s] = el.value;
    else if (el.dataset.o) s.options[el.dataset.o] = el.value;
    drawChainPreview();
  });
  $('#chain-form').addEventListener('click', (ev) => {
    const b = ev.target.closest('button');
    if (!b) return;
    const box = b.closest('.chain-step'), i = box ? +box.dataset.step : -1, d = b.dataset;
    if (d.template) {
      chainSteps = CHAIN_TEMPLATES[d.template].map((v) => newStep(v, [
        { label: 'quick', to: '', when: 'short or simple questions' }, { label: 'hard', to: '', when: 'code, math or long reasoning' }]));
    } else if (d.addStep) {
      const step = newStep(d.addStep);
      // hearing comes first and speaking last, whatever order they are added in
      const end = chainSteps.length - (chainSteps.length && chainSteps[chainSteps.length - 1].verb === 'speak' ? 1 : 0);
      chainSteps.splice(d.addStep === 'transcribe' ? 0 : d.addStep === 'speak' ? chainSteps.length : end, 0, step);
    } else if ('delStep' in d) chainSteps.splice(i, 1);
    else if ('upStep' in d) chainSteps.splice(i - 1, 0, ...chainSteps.splice(i, 1));
    else if ('addRoute' in d) chainSteps[i].routes.push({ label: '', to: '', when: '' });
    else if (d.delRoute) chainSteps[i].routes.splice(+d.delRoute, 1);
    else return;
    renderChain();
  });
  async function openChainDialog(name) {
    const f = $('#chain-form');
    f.reset();
    formError(f, '');
    cfg = await api('/api/config');
    chainEditing = name || null;
    const sp = name ? cfg.endpoints[name] : null;
    $('#chain-title').textContent = name ? `Edit ${name}` : 'New chain';
    $('#chain-save').textContent = name ? 'Save changes' : 'Create chain';
    f.elements.name.value = name || '';
    f.elements.name.readOnly = !!name;
    f.elements.max_concurrency.value = sp ? sp.max_concurrency : 16;
    $('#chain-flow-field').hidden = !!name;
    chainSteps = sp ? chainFromConfig(sp.chain) : [];
    renderChain();
    $('#chain-dialog').showModal();
  }
  $('#chain-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const f = ev.target, name = chainEditing || f.elements.name.value.trim();
    if (!chainSteps.length) { formError(f, 'Add at least one step.'); return; }
    for (const s of chainSteps) {
      const labels = s.routes.map((r) => r.label.trim().toLowerCase());
      if (new Set(labels).size !== labels.length) { formError(f, 'Each choice needs a label of its own.'); return; }
    }
    const withFlow = !chainEditing && f.elements.flow.checked;
    if (withFlow && status.models.some((m) => m.name === name || m.aliases.includes(name))) {
      formError(f, `There is already a flow that answers to ${name}. Pick another name, or untick the box and add the chain to a flow yourself.`);
      return;
    }
    const body = { chain: chainToConfig(), max_concurrency: Number(f.elements.max_concurrency.value) || 16 };
    const picked = new Set(chainSteps.flatMap((s) => [s.flow, ...s.routes.map((r) => r.to)]).filter((n) => n.startsWith('+')).map((n) => n.slice(1)));
    if (withFlow && picked.has(name)) { formError(f, `A step needs a flow named ${name} for that model. Pick another name for the chain.`); return; }
    try {
      for (const n of picked) if (!flowByName(n)) await post('/api/flows', { name: n, pool: [n] });
      if (picked.size) await tick();       // so that a second try, after an error below, finds them made
      if (chainEditing) await post(`/api/endpoints/${enc(name)}`, body, 'PUT');
      else {
        await post('/api/endpoints', { name, ...body });
        chainEditing = name;       // it exists now: a second try at the flow must not add it again
        if (withFlow) await post('/api/flows', { name, pool: [name] });
      }
      $('#chain-dialog').close();
      await tick();
    } catch (e) { formError(f, e.message); }
  });
  $$('[data-new-chain]').forEach((b) => b.addEventListener('click', () => openChainDialog(null).catch((e) => banner(e.message))));

  // ------------------------------------------------------------- actions
  document.addEventListener('click', async (ev) => {
    const b = ev.target.closest('button');
    if (!b || b.closest('dialog')) return;
    const d = b.dataset;
    try {
      if (d.pause) {
        if (!(await confirmAction(`Pause ${d.pause}?`, `No new requests go to ${d.pause} from any flow; requests already running finish. It stays paused, even across restarts, until you resume it.`, 'Pause'))) return;
        await post(`/api/endpoints/${enc(d.pause)}/pause`);
      } else if (d.resume) {
        await post(`/api/endpoints/${enc(d.resume)}/resume`);
      } else if (d.signin) {
        await openSignin(d.signin, d.kind || 'endpoints');
        return;
      } else if (d.signout) {
        const whose = d.kind === 'providers' ? 'this provider; every model from it stops' : 'this model; flows using it skip it';
        if (!(await confirmAction(`Sign ${d.signout} out of ChatGPT?`, `llmanifold forgets the ChatGPT sign-in for ${whose} until someone signs in again.`, 'Sign out', true))) return;
        await api(`/api/${d.kind || 'endpoints'}/${enc(d.signout)}/chatgpt`, { method: 'DELETE' });
      } else if (d.addFrom) {
        await openModelDialog(null, d.addFrom);
        return;
      } else if (d.editProvider) {
        await openProviderDialog(d.editProvider);
        return;
      } else if (d.deleteProvider) {
        if (!(await confirmAction(`Remove the ${d.deleteProvider} provider?`, 'llmanifold forgets its address and saved key. Models that come from it must be removed or moved first.', 'Remove', true))) return;
        await api(`/api/providers/${enc(d.deleteProvider)}`, { method: 'DELETE' });
      } else if (d.limits) {
        await openLimitsDialog(d.flow, d.limits, !!d.fallback);
        return;
      } else if (d.flowSettings) {
        await openSettingsDialog(d.flowSettings);
        return;
      } else if (d.addMember) {
        openMemberDialog(d.addMember);
        return;
      } else if (d.removeMember) {
        if (!(await confirmAction(`Remove ${d.removeMember} from ${d.flow}?`, `${d.flow} stops sending requests to it. The model itself stays, along with any other flows that use it.`, 'Remove', true))) return;
        await api(`/api/flows/${enc(d.flow)}/members/${enc(d.removeMember)}`, { method: 'DELETE' });
      } else if (d.deleteFlow) {
        if (!(await confirmAction(`Delete the ${d.deleteFlow} flow?`, `Clients asking for ${d.deleteFlow} or its other names will get “unknown model”. Its models stay.`, 'Delete flow', true))) return;
        await api(`/api/flows/${enc(d.deleteFlow)}`, { method: 'DELETE' });
      } else if (d.editModel) {
        const chain = (status.endpoints.find((e) => e.name === d.editModel) || {}).steps;
        await (chain ? openChainDialog(d.editModel) : openModelDialog(d.editModel));
        return;
      } else if (d.deleteModel) {
        const sp = cfg && cfg.endpoints[d.deleteModel];
        const used = sp && sp.flows.length ? ` It's also taken out of ${sp.flows.join(', ')}.` : '';
        if (!(await confirmAction(`Remove ${d.deleteModel}?`, `llmanifold forgets this model and its saved key.${used}`, 'Remove', true))) return;
        await api(`/api/endpoints/${enc(d.deleteModel)}?force=1`, { method: 'DELETE' });
      } else if (d.auth) {
        const mode = d.mode;
        const text = mode === 'open' ? 'Anyone who can reach the API will be able to use this flow without a token.'
          : 'Requests without a valid token for this flow will be refused.';
        if (!(await confirmAction(`Make ${d.auth} ${mode === 'open' ? 'open' : 'token-only'}?`, text, mode === 'open' ? 'Make open' : 'Require tokens'))) return;
        await post(`/api/models/${enc(d.auth)}/auth`, { mode });
      } else if (d.revoke) {
        if (!(await confirmAction(`Revoke ${d.label}?`, 'Clients using this token will be refused on token-only flows straight away.', 'Revoke', true))) return;
        await api(`/api/tokens/${d.revoke}`, { method: 'DELETE' });
        $('#new-token').hidden = true;
      } else if (d.table) {
        openTables.has(d.table) ? openTables.delete(d.table) : openTables.add(d.table);
        drawCharts();
        return;
      } else return;
      banner('');
      await tick();
    } catch (e) { banner(e.message); }
  });

  $('#token-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const fd = new FormData(ev.target);
    try {
      const t = await post('/api/tokens', { label: fd.get('label'), models: (fd.get('models') || '*'), background: fd.get('background') === 'on' });
      const box = $('#new-token');
      box.hidden = false;
      box.innerHTML = `Token for <b>${esc(t.label)}</b> created. Copy it now: it won't be shown again.<code>${esc(t.token)}</code>`;
      ev.target.reset();
      banner('');
      await renderAccess();
    } catch (e) { banner(e.message); }
  });

  // ------------------------------------------------------------- setup
  // Drawn when the view opens, not on every poll: a redraw would undo ticks and names being typed.
  let setupData = null, sysData = null, setupLoaded = false;
  let engines = null;                 // model servers found: at the usual addresses, then the ones asked for
  const enginesAsked = [];
  const olderShown = new Set(), ticks = new Map();    // ticks: what the person chose, over what was suggested
  function cliHtml(c) {
    const state = !c.installed ? ['not installed', 'warn'] : c.problem ? ['can’t be used', 'warn'] : c.logged_in === false ? ['not signed in', 'warn'] : ['ready', ''];
    const head = `<div class="cli-head"><b>${esc(c.label)}</b><span class="chip ${state[1]}">${state[0]}</span>
      ${c.version ? `<span class="chip">v${esc(c.version)}</span>` : ''}<span class="chain">${esc(c.path || '')}</span></div>`;
    if (!c.installed) return `<div class="cli">${head}<p class="muted">Not found on this computer. <a href="${esc(c.install)}" target="_blank" rel="noopener">Install it</a>, sign in, then Check again.</p></div>`;
    if (c.problem) return `<div class="cli">${head}<p class="muted">${esc(c.problem)}. Then Check again.</p></div>`;
    if (c.logged_in === false) return `<div class="cli">${head}<p class="muted">Installed, but not signed in. Run <code>${esc(c.sign_in)}</code> in a terminal, then Check again.</p></div>`;
    if (!c.models.length) return `<div class="cli">${head}<p class="muted">It listed no models. If it isn’t signed in yet, run <code>${esc(c.sign_in)}</code>, then Check again.</p></div>`;
    const older = c.models.filter((m) => m.legacy).length, open = olderShown.has(c.dialect);
    const rows = c.models.filter((m) => open || !m.legacy).map((m) => `<tr class="${m.legacy ? 'older' : ''} ${m.exists ? 'there' : ''}" data-id="${esc(m.id)}">
      <td><input type="checkbox" data-pick aria-label="Add ${esc(m.label)}" ${(ticks.has(c.dialect + ' ' + m.id) ? ticks.get(c.dialect + ' ' + m.id) : m.suggested) && !m.exists ? 'checked' : ''} ${m.exists ? 'disabled' : ''}></td>
      <td><b>${esc(m.label)}</b>${m.exists ? ' <span class="chip">added</span>' : ''}</td>
      <td><input data-name value="${esc(m.name)}" aria-label="Name for ${esc(m.label)}" ${m.exists ? 'disabled' : ''}></td>
      <td class="chain wrap">${m.aliases.length ? esc(m.aliases.join(', ')) : '–'}</td>
      <td class="mono">${esc(m.model)}</td>
      <td>${m.efforts.length && !m.exists ? `<select data-effort aria-label="Reasoning for ${esc(m.label)}"><option value="">CLI’s default</option>${m.efforts.map((e) => `<option ${e === m.reasoning_effort ? 'selected' : ''}>${esc(e)}</option>`).join('')}</select>` : '–'}</td></tr>`).join('');
    return `<div class="cli" data-cli="${esc(c.dialect)}">${head}
      <div class="cli-opts"><span>Provider <b>${esc(c.provider.name)}</b> ${c.provider.exists ? '(already added)' : '(new)'}</span>
        <label>Requests at once <input type="number" min="1" max="64" data-at-once value="${c.provider.max_concurrency || 3}" ${c.provider.exists ? 'disabled' : ''}></label></div>
      <div class="table-wrap"><table class="grid">
        <thead><tr><th></th><th>Model</th><th>Name clients ask for</th><th>Also answers to</th><th>Asks the CLI for</th><th>Reasoning</th></tr></thead>
        <tbody>${rows}</tbody></table></div>
      ${older ? `<button class="small ghost" data-older="${esc(c.dialect)}">${open ? 'Hide' : 'Show'} ${older} older model${older === 1 ? '' : 's'}</button>` : ''}</div>`;
  }
  function engineHtml(e) {
    const head = `<div class="cli-head"><b>${esc(e.label || 'Engine')}</b>${e.error ? '<span class="chip warn">no answer</span>'
      : `<span class="chip">${e.dialect === 'whisper-cpp' ? 'speech to text' : 'OpenAI-style API'}</span>`}<span class="chain">${esc(e.url)}</span></div>`;
    if (e.error) return `<div class="cli">${head}<p class="muted">${esc(e.error[0].toUpperCase() + e.error.slice(1))}. Is it running, and is that its address?</p></div>`;
    if (!e.models.length) return `<div class="cli">${head}<p class="muted">It answered, but listed no models. Load one in it, then Check again.</p></div>`;
    const rows = e.models.map((m) => `<tr class="${m.exists ? 'there' : ''}" data-id="${esc(m.id)}">
      <td><input type="checkbox" data-pick aria-label="Add ${esc(m.label)}" ${(ticks.has(e.url + ' ' + m.id) ? ticks.get(e.url + ' ' + m.id) : m.suggested) && !m.exists ? 'checked' : ''} ${m.exists ? 'disabled' : ''}></td>
      <td class="wrap"><b>${esc(m.label)}</b>${m.exists ? ' <span class="chip">added</span>' : ''}</td>
      <td><input data-name value="${esc(m.name)}" aria-label="Name for ${esc(m.label)}" ${m.exists ? 'disabled' : ''}></td>
      <td class="chain">${esc(m.takes || (e.dialect === 'whisper-cpp' ? 'audio in' : '–'))}</td></tr>`).join('');
    return `<div class="cli" data-engine="${esc(e.url)}">${head}
      <div class="cli-opts"><label>Requests at once <input type="number" min="1" max="64" data-at-once value="1"></label></div>
      <div class="table-wrap"><table class="grid">
        <thead><tr><th></th><th>Model</th><th>Name clients ask for</th><th>Besides text</th></tr></thead>
        <tbody>${rows}</tbody></table></div></div>`;
  }
  function enginePicks() {
    return $$('#setup-engines .cli[data-engine]').map((el) => {
      const e = engines.find((x) => x.url === el.dataset.engine);
      const models = $$('tbody tr', el).filter((tr) => $('[data-pick]', tr).checked && !$('[data-pick]', tr).disabled).map((tr) => {
        const m = e.models.find((x) => x.id === tr.dataset.id);
        return { model: m.model, name: $('[data-name]', tr).value.trim() };
      });
      return { url: e.url, dialect: e.dialect, max_concurrency: Number($('[data-at-once]', el).value) || 1, models };
    }).filter((e) => e.models.length);
  }
  function drawEngines() {
    $('#setup-engines').innerHTML = engines.map(engineHtml).join('')
      || '<div class="empty">None answered at the usual addresses on this computer. If one is running, enter its address above.</div>';
    syncSetup();
  }
  async function loadEngines() {
    // the usual addresses in one request, then each address the person asked about
    const lists = await Promise.all([api('/api/setup/engines'),
      ...enginesAsked.map((u) => api('/api/setup/engines?url=' + enc(u)).catch((e) => ({ engines: [{ url: u, label: '', error: e.message }] })))]);
    const seen = new Set();
    engines = lists.flatMap((l) => l.engines).reverse().filter((e) => !seen.has(e.url) && seen.add(e.url)).reverse();
    drawEngines();
  }
  $('#engine-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const f = ev.target, url = f.elements.url.value.trim(), b = $('button', f);
    if (!url) return;
    b.disabled = true;
    try {
      const got = (await api('/api/setup/engines?url=' + enc(url))).engines;
      for (const e of got) {
        if (!enginesAsked.includes(e.url)) enginesAsked.push(e.url);
        engines = [...(engines || []).filter((x) => x.url !== e.url), e];
      }
      f.reset();
      drawEngines();
    } catch (e) { banner(e.message); } finally { b.disabled = false; }
  });
  function setupPicks() {
    return $$('#setup-clis .cli[data-cli]').map((el) => {
      const c = setupData.clis.find((x) => x.dialect === el.dataset.cli);
      const models = $$('tbody tr', el).filter((tr) => $('[data-pick]', tr).checked && !$('[data-pick]', tr).disabled).map((tr) => {
        const m = c.models.find((x) => x.id === tr.dataset.id), eff = $('[data-effort]', tr);
        return { id: m.id, model: m.model, name: $('[data-name]', tr).value.trim(), aliases: m.aliases, reasoning_effort: eff ? eff.value || null : null };
      });
      return { dialect: c.dialect, max_concurrency: Number($('[data-at-once]', el).value) || null, models };
    }).filter((c) => c.models.length);
  }
  function syncSetup() {
    const n = (setupData ? setupPicks().reduce((k, c) => k + c.models.length, 0) : 0)
      + (engines ? enginePicks().reduce((k, e) => k + e.models.length, 0) : 0);
    $('#setup-apply').disabled = !n;
    $('#setup-apply').textContent = n ? `Set up ${n} model${n === 1 ? '' : 's'}` : 'Set up the ticked models';
    if (!$('#setup-note').dataset.done) {
      $('#setup-note').textContent = n
        ? `Adds ${n === 1 ? 'it' : 'each'} to llmanifold with a route of ${n === 1 ? 'its' : 'its own'}, so clients can ask for ${n === 1 ? 'it' : 'them'} by the name${n === 1 ? '' : 's'} shown.`
        : 'Tick a model above to set it up.';
    }
  }
  function drawSetup() {
    $('#setup-clis').innerHTML = setupData.clis.map(cliHtml).join('');
    syncSetup();
  }
  function drawSystem() {
    const s = sysData, a = s.autostart, row = (title, text, button) => `<div class="sys-row"><div><b>${title}</b><p class="muted">${text}</p></div>${button || ''}</div>`;
    const startText = a.supported && s.service ? 'llmanifold runs here as a service, which starts by itself. This shows its tray icon each time you sign in.'
      : a.supported ? 'Runs llmanifold with its tray icon each time you sign in to this computer.'
      : s.platform === 'darwin' ? 'Not available on macOS yet. Start it yourself with <code>llmanifold tray</code>.'
        : 'Needs the tray app: <code>pip install "llmanifold[tray]"</code>, then start it with <code>llmanifold tray</code>.';
    $('#setup-system').innerHTML = [
      row('Start when I sign in', startText, a.supported ? `<button class="${a.enabled ? 'secondary' : ''}" data-autostart="${a.enabled ? 0 : 1}">${a.enabled ? 'Turn off' : 'Turn on'}</button>` : ''),
      row('Tray icon', s.tray.running ? 'Running: the icon by the clock shows what is left of each plan and can pause models, restart or quit.'
        : s.tray.available ? 'Not part of this llmanifold, which was started without it. <code>llmanifold tray</code> shows an icon for it.'
          : 'Not installed: <code>pip install "llmanifold[tray]"</code> adds an icon by the clock and starting with the session.'),
      row('Who can reach the API', (s.api_local ? 'Only programs on this computer.' : 'Any device that can reach this computer on the network.')
        + ` Clients here use <code>${esc(s.api_url)}</code>.` + (!s.api_local && s.open_flows.length ? ` <span class="bad">Open to anyone who can reach it: ${esc(s.open_flows.join(', '))}.</span>` : ''),
      `<button class="secondary edit-only" data-listen="${s.api_local ? 'network' : 'local'}">${s.api_local ? 'Let other devices in…' : 'This computer only'}</button>`),
      row('Files', `Config <code>${esc(s.config || 'none')}</code><br>Data and log <code>${esc(s.data_dir)}</code>`),
    ].join('');
  }
  async function renderSetup(refresh = false) {
    setupLoaded = true;
    const found = loadEngines().catch((e) => { $('#setup-engines').innerHTML = `<div class="empty">${esc(e.message)}</div>`; });
    [setupData, sysData] = await Promise.all([api('/api/setup' + (refresh ? '?refresh=1' : '')), api('/api/system')]);
    drawSetup();
    drawSystem();
    await found;
  }
  $('#view-setup').addEventListener('change', (ev) => {
    const box = ev.target.closest('[data-pick]');
    if (box) ticks.set((box.closest('.cli').dataset.cli || box.closest('.cli').dataset.engine) + ' ' + box.closest('tr').dataset.id, box.checked);
    syncSetup();
  });
  $('#view-setup').addEventListener('input', syncSetup);
  $('#view-setup').addEventListener('click', async (ev) => {
    const b = ev.target.closest('button');
    if (!b) return;
    try {
      if (b.id === 'setup-refresh') {
        b.disabled = true;
        delete $('#setup-note').dataset.done;
        try { await renderSetup(true); } finally { b.disabled = false; }
      } else if (b.dataset.older) {
        olderShown.has(b.dataset.older) ? olderShown.delete(b.dataset.older) : olderShown.add(b.dataset.older);
        drawSetup();
      } else if (b.id === 'setup-apply') {
        const err = $('#setup-error');
        err.hidden = true;
        b.disabled = true;
        try {
          const r = await post('/api/setup', { clis: setupPicks(), engines: enginePicks() });
          const names = r.added.flows.length ? r.added.flows : r.added.endpoints;
          $('#setup-note').dataset.done = '1';
          $('#setup-note').innerHTML = names.length
            ? `<span class="good">Set up ${esc(names.join(', '))}.</span> Clients can ask for ${names.length === 1 ? 'it' : 'them'} now. <a href="#test">Try one on the Test page</a>, or change the routes under <a href="#access">Models and tokens</a>.`
            : 'Nothing new: those are already set up.';
          status = await api('/api/status');
          await renderSetup();
        } catch (e) {
          err.hidden = false;
          err.textContent = e.message;
          syncSetup();
        }
      } else if (b.dataset.autostart) {
        await post('/api/system/autostart', { enabled: b.dataset.autostart === '1' });
        sysData = await api('/api/system');
        drawSystem();
      } else if (b.dataset.listen === 'network') {
        formError($('#listen-form'), '');
        $('#listen-dialog').showModal();
      } else if (b.dataset.listen === 'local') {
        await post('/api/system/listen', { api: 'local' });
        sysData = await api('/api/system');
        drawSystem();
      }
    } catch (e) { banner(e.message); }
  });
  $('#listen-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const f = ev.target;
    try {
      const r = await post('/api/system/listen', { api: 'network', require_tokens: f.elements.require_tokens.checked });
      $('#listen-dialog').close();
      sysData = await api('/api/system');
      drawSystem();
      if (r.restart) banner('Saved. Restart llmanifold for the API to listen on the new address.');
    } catch (e) { formError(f, e.message); }
  });

  // ------------------------------------------------------------- polling
  let firstLook = true;
  async function refreshView(force = false) {
    if (!status) return;
    try {
      if (view === 'overview') renderOverview();
      else if (view === 'requests') await renderRequests(force);
      else if (view === 'access') await renderAccess();
      else if (view === 'test') renderTest();
      else if (view === 'setup' && (force || !setupLoaded)) await renderSetup();
    } catch (e) { banner(e.message); }
  }
  async function tick() {
    try {
      status = await api('/api/status');
      who = status.who;
      lastOk = Date.now();
      document.body.classList.toggle('can-edit', canEdit());
      $('#who').textContent = who.ip;
      $('#ver').textContent = 'v' + status.version;
      window.manifoldArt?.setLoad(status.endpoints.reduce((n, e) => n + (e.inflight || 0), 0));
      if (firstLook && status.setup_needed && !location.hash) location.hash = '#setup';   // nothing to route to yet
      firstLook = false;
      if (status.reload_error) banner('The config file has an error, so the previous config is still in use: ' + status.reload_error);
      else if (!status.editable) banner('llmanifold can’t write its config file, so models and flows can only be changed by editing it.');
      if (!$$('dialog').some((d) => d.open)) await refreshView();
    } catch (e) {
      banner(e.message === 'forbidden' ? 'This address may not use the admin site.' : 'Lost contact with llmanifold: ' + e.message);
    }
    const stale = Date.now() - lastOk > 6000;
    $('#live-dot').classList.toggle('stale', stale);
    $('#live').textContent = stale ? 'not updating' : 'live';
  }
  show(location.hash.slice(1) || 'overview');
  tick();
  setInterval(() => { if (!document.hidden) tick(); }, 2000);
})();
