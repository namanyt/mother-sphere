(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const SVG_NS = "http://www.w3.org/2000/svg";

  const state = {
    systems: [], recent: [], stats: {}, started_at: null,
    nodes: {}, feed: [], seen: new Set(),
  };

  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (m) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[m]));
  const cut = (s, n) => { s = String(s ?? ""); return s.length > n ? s.slice(0, n - 1) + "…" : s; };
  const fmtLat = (ms) => ms == null ? "—" : (ms >= 1000 ? (ms / 1000).toFixed(1) + " s" : ms + " ms");
  const fmtTokens = (n) => {
    n = Number(n || 0);
    if (n >= 1e6) return (n / 1e6).toFixed(2) + "M";
    if (n >= 1e3) return (n / 1e3).toFixed(1) + "k";
    return String(n);
  };
  const fmtCost = (c) => {
    c = Number(c || 0);
    if (!c) return "$0";
    return "$" + (c < 0.01 ? c.toFixed(4) : c.toFixed(2));
  };

  // ---------- clock / uptime
  function tickClock() {
    $("clock").textContent = new Date().toTimeString().slice(0, 8);
    if (state.started_at) {
      const s = Math.max(0, Math.floor((Date.now() - Date.parse(state.started_at)) / 1000));
      const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
      $("uptime").textContent = `up ${h}h ${String(m).padStart(2, "0")}m`;
    }
  }
  setInterval(tickClock, 1000);
  tickClock();

  // ---------- CDR feed (built from hub events)
  function feedItem(ev) {
    switch (ev.type) {
      case "message.sent":
        return { cls: "", key: `s:${ev.message_id}`, html: `${esc(ev.from_sys)} → ${esc(ev.to_sys)} <span class="quote">“${esc(cut(ev.preview, 90))}”</span>` };
      case "message.reply":
        return { cls: "reply", key: `r:${ev.message_id}`, html: `↩ ${esc(ev.to_sys)} → ${esc(ev.from_sys)} <span class="quote">“${esc(cut(ev.reply_preview, 90))}”</span> <span class="lat">· ${fmtLat(ev.latency_ms)}${ev.delayed ? " · async" : ""}</span>` };
      case "message.timeout":
        return { cls: "sys", html: `${esc(ev.from_sys)} → ${esc(ev.to_sys)} still working after ${ev.waited_s}s` };
      case "message.failed":
        return { cls: "fail", html: `✖ ${esc(ev.from_sys)} → ${esc(ev.to_sys)} failed: ${esc(ev.error || "error")}` };
      case "registry.registered":
        return { cls: "sys", html: `◉ ${esc(ev.system)} joined the switchboard` };
      case "registry.updated":
        return { cls: "sys", html: `◉ ${esc(ev.system)} updated its card` };
      case "registry.removed":
        return { cls: "sys", html: `○ ${esc(ev.system)} left the switchboard` };
      case "presence":
        return { cls: ev.online ? "sys" : "fail", html: `${esc(ev.system)} ${ev.online ? "online" : "OFFLINE"}` };
      case "status":
        return { cls: "sys", html: `${esc(ev.system)} status: ${esc(ev.status || "—")}` };
      case "notify.sent":
        return { cls: "sys", html: `↳ notification delivered to ${esc(ev.to)}` };
      case "line.model":
        return { cls: "sys", html: `${esc(ev.system)} model → ${esc(ev.model || "default")}` };
      default:
        return null;
    }
  }

  function addFeed(ev) {
    const item = feedItem(ev);
    if (!item) return;
    const key = item.key || `${ev.ts}|${ev.type}|${ev.system || ev.message_id || ev.to || ""}`;
    if (state.seen.has(key)) return;
    state.seen.add(key);
    state.feed.unshift({ t: String(ev.ts || "").slice(11, 19), cls: item.cls, html: item.html });
    if (state.feed.length > 90) state.feed.length = 90;
  }

  function renderFeed() {
    $("feed").innerHTML = state.feed
      .map((f) => `<div class="fi ${f.cls}"><span class="t">${esc(f.t)}</span><span class="c">${f.html}</span></div>`)
      .join("");
  }

  // ---------- lines column
  function usageLine(sid) {
    const u = ((state.stats || {}).by_system || {})[sid];
    if (!u || !(u.sent || u.received)) return "";
    const parts = [`TX ${u.sent}`, `RX ${u.received}`];
    const outN = (u.answered_out || 0) + (u.failed_out || 0);
    if (outN) parts.push(`OK ${Math.round(((u.answered_out || 0) / outN) * 100)}%`);
    if (u.avg_latency_ms != null) parts.push(`ACD ${fmtLat(u.avg_latency_ms)}`);
    if ((u.tokens_in || 0) + (u.tokens_out || 0)) parts.push(`TOK ${fmtTokens((u.tokens_in || 0) + (u.tokens_out || 0))}`);
    if (u.cost_usd) parts.push(fmtCost(u.cost_usd));
    return `<div class="usage">${parts.join(" · ")}</div>`;
  }

  function planLine(plan) {
    const g = plan && plan.go;
    if (!g) return "";
    const pct = (m) => (m && m.percent != null) ? Math.round(m.percent) + "%" : "—";
    const limited = [g.rolling, g.weekly, g.monthly].some((m) => m && m.limited);
    const parts = ["GO", `roll ${pct(g.rolling)}`, `wk ${pct(g.weekly)}`, `mo ${pct(g.monthly)}`];
    return `<div class="plan${limited ? " limited" : ""}">${parts.join(" · ")}${limited ? " · LIMITED" : ""}</div>`;
  }

  const modelCache = {};
  const modelLoading = {};
  let pendingPickerSid = null;
  const picker = { sid: null, query: "", models: [], current: "", def: null };

  function ensureModels(sid) {
    if (modelCache[sid] || modelLoading[sid]) return;
    modelLoading[sid] = true;
    fetch(`/api/models/${encodeURIComponent(sid)}`, { cache: "no-store" })
      .then((r) => r.json())
      .then((d) => { if (d && d.ok) modelCache[sid] = d; })
      .catch(() => {})
      .finally(() => {
        modelLoading[sid] = false;
        renderSystems();
        if (pendingPickerSid === sid && modelCache[sid]) { pendingPickerSid = null; openPicker(sid); }
      });
  }

  function modelLabel(s) {
    const cache = modelCache[s.id];
    if (s.model) {
      const m = cache && cache.models.find((x) => x.ref === s.model);
      return m ? `${m.name} · ${m.provider}` : s.model;
    }
    return "default" + (cache && cache.default ? " · " + cache.default : "");
  }

  function modelRow(s) {
    ensureModels(s.id);
    return `<div class="model-row"><span class="model-k">MODEL</span><button type="button" class="model-btn" data-system="${esc(s.id)}" title="Search and choose a model">${esc(modelLabel(s))}</button></div>`;
  }

  // ----- searchable model picker
  function openPicker(sid) {
    if (!modelCache[sid]) { pendingPickerSid = sid; ensureModels(sid); return; }
    const cache = modelCache[sid];
    picker.sid = sid;
    picker.query = "";
    picker.models = cache.models || [];
    picker.current = ((state.systems.find((x) => x.id === sid) || {}).model) || "";
    picker.def = cache.default || null;
    $("picker-title").textContent = `MODEL · ${sid}`;
    $("picker-search").value = "";
    $("model-picker").hidden = false;
    renderPickerList();
    setTimeout(() => { try { $("picker-search").focus(); } catch (e) {} }, 30);
  }
  function closePicker() {
    $("model-picker").hidden = true;
    picker.sid = null;
    pendingPickerSid = null;
  }
  function renderPickerList() {
    const q = picker.query.trim().toLowerCase();
    const rows = [];
    if (!q || "default".includes(q) || String(picker.def || "").toLowerCase().includes(q)) {
      rows.push({ ref: "", name: "default", sub: picker.def ? "instance default · " + picker.def : "instance default", current: picker.current === "" });
    }
    let matches = picker.models;
    if (q) {
      const parts = q.split(/\s+/);
      matches = picker.models.filter((m) => {
        const hay = (m.name + " " + m.provider + " " + m.ref + " " + (m.variants || []).join(" ")).toLowerCase();
        return parts.every((p) => hay.includes(p));
      });
    }
    const cap = 200;
    for (const m of matches.slice(0, cap)) {
      rows.push({
        ref: m.ref, name: m.name,
        sub: m.provider + " · " + m.ref + ((m.variants || []).length ? " · variants: " + m.variants.join("/") : ""),
        current: picker.current === m.ref,
      });
    }
    $("picker-list").innerHTML = rows.length
      ? rows.map((r) => `<button type="button" class="pick-row${r.current ? " current" : ""}" data-ref="${esc(r.ref)}"><span class="pick-name">${r.current ? "● " : ""}${esc(r.name)}</span><span class="pick-sub">${esc(r.sub)}</span></button>`).join("")
      : `<div class="picker-empty">no models match “${esc(picker.query)}”</div>`;
    $("picker-hint").textContent = q
      ? `${matches.length} match${matches.length === 1 ? "" : "es"}${matches.length > cap ? ` — showing first ${cap}` : ""} · Enter picks the first, Esc closes`
      : `${picker.models.length} models — type to search`;
  }
  async function chooseModel(sid, ref) {
    closePicker();
    try {
      const r = await fetch(`/api/models/${encodeURIComponent(sid)}`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ model: ref || "default" }),
      });
      const d = await r.json();
      if (d && d.ok) { delete modelCache[sid]; scheduleRefresh(60); }
    } catch (err) { /* ignore */ }
  }
  document.addEventListener("click", (e) => {
    const btn = e.target && e.target.closest ? e.target.closest(".model-btn") : null;
    if (btn) { openPicker(btn.dataset.system); return; }
    if (e.target && e.target.id === "model-picker") { closePicker(); return; }
    const row = e.target && e.target.closest ? e.target.closest(".pick-row") : null;
    if (row && picker.sid) { chooseModel(picker.sid, row.dataset.ref); return; }
    if (e.target && e.target.id === "picker-close") { closePicker(); }
  });
  document.addEventListener("input", (e) => {
    if (e.target && e.target.id === "picker-search") { picker.query = e.target.value; renderPickerList(); }
  });
  document.addEventListener("keydown", (e) => {
    if ($("model-picker").hidden) return;
    if (e.key === "Escape") { closePicker(); return; }
    if (e.key === "Enter" && document.activeElement === $("picker-search")) {
      const first = document.querySelector("#picker-list .pick-row");
      if (first) { e.preventDefault(); chooseModel(picker.sid, first.dataset.ref); }
    }
  });

  function renderSystems() {
    const sys = state.systems;
    $("line-count").textContent = String(sys.length);
    $("system-cards").innerHTML = sys.map((s) => `
      <div class="card ${s.online ? "" : "offline"}">
        <div class="row1">
          <span class="led ${s.online ? "on" : "off"}"></span>
          <span class="name">${esc(s.label || s.id)}</span>
          <span class="id">${esc(s.id)}</span>
          <span class="lat">${s.online ? (s.latency_ms != null ? s.latency_ms + " ms" : "online") : "offline"}</span>
        </div>
        <div class="intro">${esc(s.introduction || "")}</div>
        ${s.status ? `<div class="status">▸ ${esc(s.status)}</div>` : ""}
        ${usageLine(s.id)}
        ${planLine(s.plan)}
        ${modelRow(s)}
        ${(s.tags || []).length ? `<div class="tags">${s.tags.map((t) => `<span class="tag">${esc(t)}</span>`).join("")}</div>` : ""}
      </div>`).join("");

    const offline = sys.filter((s) => !s.online).length;
    const ls = $("link-status");
    if (!sys.length) { ls.textContent = "NO LINES"; ls.className = "link-status"; }
    else if (offline) { ls.textContent = `${offline} LINK${offline > 1 ? "S" : ""} DOWN`; ls.className = "link-status alarm"; }
    else { ls.textContent = "ALL LINKS NOMINAL"; ls.className = "link-status nominal"; }
    $("board-sub").textContent = `${sys.length - offline}/${sys.length} online`;
  }

  // ---------- stats bar (telecom telemetry)
  function renderStats() {
    const st = state.stats || {};
    $("st-today").textContent = st.messages_today ?? 0;
    $("st-asr").textContent = st.asr != null ? Math.round(st.asr * 100) + "%" : "—";
    $("st-latency").textContent = st.avg_latency_ms != null ? fmtLat(st.avg_latency_ms) : "—";
    $("st-p95").textContent = st.p95_latency_ms != null ? fmtLat(st.p95_latency_ms) : "—";
    $("st-pdd").textContent = st.avg_delivery_ms != null ? fmtLat(st.avg_delivery_ms) : "—";
    $("st-tokens").textContent = fmtTokens(st.total_tokens ?? 0);
    $("st-cost").textContent = fmtCost(st.total_cost_usd);
    $("st-pending").textContent = st.in_flight ?? st.pending ?? 0;
    $("st-failed").textContent = st.failed ?? 0;
    $("st-threads").textContent = st.threads ?? 0;
    $("st-online").textContent = `${state.systems.filter((s) => s.online).length}/${state.systems.length}`;
  }

  // ---------- traffic histogram (last 24h)
  function renderTraffic() {
    const hourly = (state.stats || {}).hourly || [];
    const peak = Math.max(1, ...hourly.map((h) => h.count || 0));
    $("traffic-peak").textContent = hourly.length ? `peak ${peak}/h · ${hourly.reduce((a, h) => a + (h.count || 0), 0)} total` : "";
    $("traffic-bars").innerHTML = hourly.map((h) => {
      const c = h.count || 0;
      const pct = Math.round((c / peak) * 100);
      return `<div class="bar ${c ? "" : "zero"}" style="height:${Math.max(3, pct)}%" title="${esc(h.hour)} · ${c}"></div>`;
    }).join("");
  }

  // ---------- SVG node graph
  function renderGraph() {
    const svg = $("graph");
    const sys = state.systems;
    const W = 860, H = 520, cx = W / 2, cy = H / 2;
    const n = sys.length;
    state.nodes = {};
    let inner = `<defs><filter id="glow" x="-60%" y="-60%" width="220%" height="220%"><feGaussianBlur stdDeviation="4" result="b"/><feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge></filter></defs>`;
    const pos = {};
    sys.forEach((s, i) => {
      let x, y;
      if (n === 1) { x = cx; y = cy; }
      else if (n === 2) { x = cx + (i === 0 ? -1 : 1) * 230; y = cy; }
      else {
        const ang = -Math.PI / 2 + (i * 2 * Math.PI) / n;
        x = cx + Math.cos(ang) * 310; y = cy + Math.sin(ang) * 175;
      }
      pos[s.id] = { x, y };
      state.nodes[s.id] = { x, y };
    });
    for (let i = 0; i < n; i++) for (let j = i + 1; j < n; j++) {
      const a = pos[sys[i].id], b = pos[sys[j].id];
      inner += `<line class="link-line" x1="${a.x}" y1="${a.y}" x2="${b.x}" y2="${b.y}"/>`;
    }
    sys.forEach((s) => {
      const p = pos[s.id];
      const online = !!s.online;
      inner += `<g class="node ${online ? "online" : "offline"}">
        <circle class="node-ring" cx="${p.x}" cy="${p.y}" r="36"/>
        <circle class="core" cx="${p.x}" cy="${p.y}" r="${online ? 7 : 5}"/>
        <text class="node-label" x="${p.x}" y="${p.y + 56}">${esc(s.label || s.id)}</text>
        <text class="node-sub" x="${p.x}" y="${p.y + 72}">${online ? (s.latency_ms != null ? s.latency_ms + " ms" : "online") : "offline"}</text>
      </g>`;
    });
    svg.innerHTML = inner;
    $("board-hint").style.display = n ? "none" : "";
  }

  function pulse(fromId, toId, back) {
    const a = state.nodes[fromId], b = state.nodes[toId];
    if (!a || !b) return;
    const svg = $("graph");
    const c = document.createElementNS(SVG_NS, "circle");
    c.setAttribute("r", "5");
    c.style.fill = back ? "#57ffa8" : "#3fd4ff";
    c.style.filter = `drop-shadow(0 0 6px ${back ? "#57ffa8" : "#3fd4ff"})`;
    svg.appendChild(c);
    const dx = b.x - a.x, dy = b.y - a.y, len = Math.hypot(dx, dy) || 1;
    const nx = -dy / len, ny = dx / len;
    const bend = 46 * (back ? -1 : 1);
    const mx = (a.x + b.x) / 2 + nx * bend, my = (a.y + b.y) / 2 + ny * bend;
    const t0 = performance.now(), dur = 850;
    function frame(t) {
      const p = Math.min(1, (t - t0) / dur), q = 1 - p;
      c.setAttribute("cx", q * q * a.x + 2 * q * p * mx + p * p * b.x);
      c.setAttribute("cy", q * q * a.y + 2 * q * p * my + p * p * b.y);
      if (p < 1) requestAnimationFrame(frame); else c.remove();
    }
    requestAnimationFrame(frame);
  }

  // ---------- state / SSE wiring
  function applyState(d) {
    state.systems = d.systems || [];
    state.recent = d.recent || [];
    state.stats = d.stats || {};
    state.started_at = d.started_at || state.started_at;
    (d.events || []).forEach(addFeed);
    renderSystems(); renderStats(); renderTraffic(); renderGraph(); renderFeed(); tickClock();
  }

  let refreshTimer = null;
  function scheduleRefresh(delay) {
    clearTimeout(refreshTimer);
    refreshTimer = setTimeout(refresh, delay ?? 350);
  }

  async function refresh() {
    try {
      const r = await fetch("/api/state", { cache: "no-store" });
      if (r.ok) applyState(await r.json());
    } catch (e) { /* keep last known state */ }
  }

  function handleEvent(ev) {
    if (ev.type === "hello") { scheduleRefresh(50); return; }
    addFeed(ev);
    renderFeed();
    if (ev.type === "message.sent") pulse(ev.from_sys, ev.to_sys, false);
    if (ev.type === "message.reply") pulse(ev.to_sys, ev.from_sys, true);
    if (ev.type === "line.model") { delete modelCache[ev.system]; scheduleRefresh(80); return; }
    if (/^(registry\.|presence$|status$|message\.|notify\.)/.test(ev.type)) scheduleRefresh(350);
  }

  function connect() {
    const es = new EventSource("/api/events");
    es.onmessage = (m) => {
      let ev; try { ev = JSON.parse(m.data); } catch (e) { return; }
      handleEvent(ev);
    };
    es.onerror = () => { /* EventSource reconnects automatically */ };
  }

  refresh().then(connect);
})();
