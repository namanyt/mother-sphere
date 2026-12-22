(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const SVG_NS = "http://www.w3.org/2000/svg";

  const state = { systems: [], stats: {}, recent: [], started_at: null, lastTs: null, nodes: {}, graphSig: "" };

  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (m) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[m]));
  const cut = (s, n) => { s = String(s ?? ""); return s.length > n ? s.slice(0, n - 1) + "…" : s; };
  const fmtLat = (ms) => ms == null ? "—" : (ms >= 1000 ? (ms / 1000).toFixed(1) + " s" : Math.round(ms) + " ms");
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

  // ---------------- clock / uptime ----------------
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

  // ---------------- activity feed (one row per message) ----------------
  const feed = { rows: [], byKey: new Map(), seen: new Set() };

  function sysRow(ev) {
    const t = String(ev.ts || "").slice(11, 19);
    let html = null;
    switch (ev.type) {
      case "registry.registered": html = `<span class="dot ok"></span><b>${esc(ev.system)}</b> joined the switchboard`; break;
      case "registry.updated": html = `<span class="dot ok"></span><b>${esc(ev.system)}</b> updated its card`; break;
      case "registry.removed": html = `<span class="dot bad"></span><b>${esc(ev.system)}</b> left the switchboard`; break;
      case "presence":
        html = `<span class="dot ${ev.online ? "ok" : "bad"}"></span><b>${esc(ev.system)}</b> ${ev.online ? "is online" : "went offline"}`;
        break;
      case "status": html = `<span class="dot"></span><b>${esc(ev.system)}</b> status — ${esc(ev.status || "—")}`; break;
      case "line.model": html = `<span class="dot"></span><b>${esc(ev.system)}</b> model → <code>${esc(ev.model || "default")}</code>`; break;
      case "notify.sent": html = `<span class="dot ok"></span>reply notification delivered to <b>${esc(ev.to)}</b>`; break;
      case "notify.failed": html = `<span class="dot bad"></span>reply notification to <b>${esc(ev.to || "?")}</b> failed`; break;
      default: return null;
    }
    return { key: `sys:${ev.ts}|${ev.type}|${ev.system || ev.to || ""}|${ev.status || ev.model || ""}`, t, html };
  }

  function feedEvent(ev) {
    const t = String(ev.ts || "").slice(11, 19);
    if (ev.type === "message.sent") {
      const key = "m:" + ev.message_id;
      if (feed.byKey.has(key)) return;
      const row = { key, kind: "msg", t, from: ev.from_sys, to: ev.to_sys, status: "pending",
                    preview: ev.preview || "", reply: "", latency: null, delayed: false, error: null };
      feed.rows.unshift(row);
      feed.byKey.set(key, row);
      return;
    }
    if (ev.type === "message.reply") {
      const key = "m:" + ev.message_id;
      let row = feed.byKey.get(key);
      if (!row) {
        row = { key, kind: "msg", t, from: ev.from_sys, to: ev.to_sys, status: "answered",
                preview: "", reply: "", latency: null, delayed: false, error: null };
        feed.rows.unshift(row);
        feed.byKey.set(key, row);
      }
      if (row.status === "answered") return;
      row.status = "answered";
      row.latency = ev.latency_ms;
      row.delayed = !!ev.delayed;
      row.reply = ev.reply_preview || "";
      return;
    }
    if (ev.type === "message.failed" || ev.type === "message.timeout") {
      const key = "m:" + ev.message_id;
      let row = feed.byKey.get(key);
      if (!row) {
        row = { key, kind: "msg", t, from: ev.from_sys, to: ev.to_sys, status: "pending",
                preview: "", reply: "", latency: null, delayed: false, error: null };
        feed.rows.unshift(row);
        feed.byKey.set(key, row);
      }
      if (ev.type === "message.failed") { row.status = "failed"; row.error = ev.error || "error"; }
      else if (row.status === "pending") row.status = "awaiting";
      return;
    }
    const s = sysRow(ev);
    if (!s || feed.seen.has(s.key)) return;
    feed.seen.add(s.key);
    feed.rows.unshift({ key: s.key, kind: "sys", t: s.t, html: s.html });
  }

  function trimFeed() {
    while (feed.rows.length > 120) {
      const r = feed.rows.pop();
      feed.byKey.delete(r.key);
    }
  }

  function renderFeed() {
    const html = feed.rows.map((r) => {
      if (r.kind === "sys") {
        return `<div class="feed-row sys"><span class="feed-time">${esc(r.t)}</span><span class="feed-sys">${r.html}</span></div>`;
      }
      let glyph, body, meta = "";
      switch (r.status) {
        case "answered": glyph = "✓"; body = r.reply || "(empty reply)"; meta = fmtLat(r.latency) + (r.delayed ? " · async" : ""); break;
        case "failed": glyph = "✗"; body = "failed — " + (r.error || "error"); break;
        case "awaiting": glyph = "…"; body = "still waiting — " + r.preview; break;
        default: glyph = "·"; body = r.preview || "";
      }
      return `<div class="feed-row msg ${r.status}">
        <span class="feed-time">${esc(r.t)}</span>
        <div class="feed-main">
          <div class="feed-top"><span class="route">${esc(r.from)} <span class="arrow">→</span> ${esc(r.to)}</span><span class="feed-meta"><span class="glyph">${glyph}</span>${meta ? " " + esc(meta) : ""}</span></div>
          <div class="feed-body">${esc(cut(body, 170))}</div>
        </div>
      </div>`;
    }).join("");
    $("feed").innerHTML = html || `<div class="feed-empty">No activity yet — messages will appear here as the lines talk.</div>`;
  }

  // ---------------- KPI strip ----------------
  function renderKpis() {
    const st = state.stats || {};
    $("k-today").textContent = st.messages_today ?? 0;
    $("k-asr").textContent = st.asr != null ? Math.round(st.asr * 100) + "%" : "—";
    $("k-avg").textContent = st.avg_latency_ms != null ? fmtLat(st.avg_latency_ms) : "—";
    $("k-p95").textContent = st.p95_latency_ms != null ? fmtLat(st.p95_latency_ms) : "—";
    $("k-pdd").textContent = st.avg_delivery_ms != null ? fmtLat(st.avg_delivery_ms) : "—";
    $("k-flight").textContent = st.in_flight ?? st.pending ?? 0;
    const faults = st.failed ?? 0;
    const kf = $("k-faults");
    kf.textContent = faults;
    kf.classList.toggle("bad", faults > 0);
    $("k-tokens").textContent = fmtTokens(st.total_tokens ?? 0);
    $("k-spend").textContent = fmtCost(st.total_cost_usd);
  }

  // ---------------- charts, routes, usage blocks ----------------
  function renderTraffic() {
    const hourly = (state.stats || {}).hourly || [];
    const counts = hourly.map((h) => h.count || 0);
    const peak = Math.max(1, ...counts);
    const total = counts.reduce((a, b) => a + b, 0);
    $("traffic-peak").textContent = hourly.length ? `${total} in 24 h · peak ${peak}/h` : "";
    $("traffic-bars").innerHTML = hourly.map((h) => {
      const c = h.count || 0;
      const pct = Math.round((c / peak) * 100);
      const when = esc(String(h.hour || "").replace("T", " ")) + ":00";
      return `<div class="bar${c ? "" : " zero"}" style="height:${Math.max(2, pct)}%" title="${when} — ${c} message${c === 1 ? "" : "s"}"></div>`;
    }).join("");
  }

  function renderReplies() {
    const msgs = (state.recent || [])
      .filter((m) => m.state === "answered" && m.latency_ms != null)
      .slice(0, 14)
      .reverse();
    const vals = msgs.map((m) => m.latency_ms);
    const max = Math.max(1, ...vals);
    const sorted = vals.slice().sort((a, b) => a - b);
    const median = sorted.length ? sorted[Math.floor(sorted.length / 2)] : null;
    $("replies-peak").textContent = vals.length ? `max ${fmtLat(max)} · median ${fmtLat(median)}` : "";
    $("reply-bars").innerHTML = vals.length
      ? msgs.map((m) => {
          const pct = Math.round((m.latency_ms / max) * 100);
          const tip = `${(m.created_at || "").slice(11, 19)} · ${m.from} → ${m.to} · ${fmtLat(m.latency_ms)}`;
          return `<div class="bar" style="height:${Math.max(3, pct)}%" title="${esc(tip)}"></div>`;
        }).join("")
      : `<div class="chart-empty">No answered messages yet</div>`;
  }

  function renderRoutes() {
    const routes = Object.values((state.stats || {}).by_route || {});
    if (!routes.length) {
      $("routes").innerHTML = `<div class="routes-empty">No routes yet — one appears after the first message between two lines.</div>`;
      return;
    }
    $("routes").innerHTML = routes.map((r) => `<div class="route-card" title="Route statistics — calls · answered · failed · average reply time">
      <span class="route-name">${esc(r.route || "")}</span>
      <span class="rs"><b>${r.calls}</b> calls</span>
      <span class="rs"><b>${r.answered}</b> answered</span>
      ${r.failed ? `<span class="rs bad"><b>${r.failed}</b> failed</span>` : ""}
      <span class="rs"><b>${r.avg_latency_ms != null ? fmtLat(r.avg_latency_ms) : "—"}</b> avg reply</span>
    </div>`).join("");
  }

  function renderModels() {
    const bm = (state.stats || {}).by_model || {};
    const rows = Object.entries(bm).sort((a, b) => (b[1].calls || 0) - (a[1].calls || 0));
    if (!rows.length) {
      $("model-usage").innerHTML = `<div class="empty-note">No replies yet — model usage appears after the first answer.</div>`;
      return;
    }
    $("model-usage").innerHTML = rows.map(([key, m]) => {
      const idx = key.indexOf("/");
      const prov = idx > 0 ? key.slice(0, idx) : "";
      const mid = idx > 0 ? key.slice(idx + 1) : key;
      const tok = (m.tokens_in || 0) + (m.tokens_out || 0);
      const tip = `${key} — ${m.calls} replies · ${m.tokens_in || 0} in / ${m.tokens_out || 0} out tokens · ${fmtCost(m.cost_usd)}`;
      return `<div class="mu-row" title="${esc(tip)}">
        <span class="mu-name">${esc(mid)}<span class="mu-prov">${esc(prov)}</span></span>
        <span class="mu-num">${m.calls}×</span>
        <span class="mu-num">${fmtTokens(tok)}</span>
        <span class="mu-num">${fmtCost(m.cost_usd)}</span>
      </div>`;
    }).join("");
  }

  function renderLifetime() {
    const st = state.stats || {};
    const facts = [
      ["Messages", `${st.messages_total ?? "—"}`, "All messages ever created (including failed attempts)"],
      ["Answered", `${st.answered ?? "—"}`, "Messages that received a reply"],
      ["Faults", `<span class="${(st.failed || 0) > 0 ? "bad" : ""}">${st.failed ?? 0}</span>`, "Failed messages — delivery errors or failed turns"],
      ["Threads", `${st.threads ?? "—"}`, "Conversation threads (one per pair of lines)"],
      ["Tokens", fmtTokens(st.total_tokens || 0), `All replies — input ${st.total_input_tokens || 0} · output ${st.total_output_tokens || 0}`],
      ["Cache read", fmtTokens(st.total_cache_read_tokens || 0), "Tokens served from the prompt cache"],
      ["Waiting time", `${Number(st.minutes_of_use || 0).toFixed(1)} min`, "Total time spent waiting for replies (minutes of use)"],
      ["Spend", fmtCost(st.total_cost_usd), "Model cost across all replies"],
    ];
    $("lifetime").innerHTML = facts.map(([k, v, t]) => `<div title="${esc(t)}"><dt>${esc(k)}</dt><dd>${v}</dd></div>`).join("");
  }

  function renderBoardMeta() {
    const sys = state.systems || [];
    const routes = Object.keys((state.stats || {}).by_route || {}).length;
    const parts = [];
    if (sys.length) parts.push(`${sys.length} line${sys.length === 1 ? "" : "s"}`);
    if (routes) parts.push(`${routes} route${routes === 1 ? "" : "s"}`);
    parts.push(state.lastTs ? `last activity ${String(state.lastTs).slice(11, 19)}` : "no activity yet");
    $("board-meta").textContent = parts.join(" · ");
  }

  // ---------------- line cards ----------------
  const models = { cache: {}, loading: {}, pendingSid: null };
  const picker = { sid: null, query: "", list: [], current: "", def: null };

  function ensureModels(sid) {
    if (models.cache[sid] || models.loading[sid]) return;
    models.loading[sid] = true;
    fetch(`/api/models/${encodeURIComponent(sid)}`, { cache: "no-store" })
      .then((r) => r.json())
      .then((d) => { if (d && d.ok) models.cache[sid] = d; })
      .catch(() => {})
      .finally(() => {
        models.loading[sid] = false;
        renderSystems();
        if (models.pendingSid === sid && models.cache[sid]) { models.pendingSid = null; openPicker(sid); }
      });
  }

  function modelLabel(s) {
    const cache = models.cache[s.id];
    if (s.model) {
      const m = cache && cache.models.find((x) => x.ref === s.model);
      return m ? `${m.name} · ${m.provider}` : s.model;
    }
    return "Default" + (cache && cache.default ? " · " + cache.default : "");
  }

  function modelRow(s) {
    ensureModels(s.id);
    const label = modelLabel(s);
    return `<div class="model-row"><span class="model-k">Model</span><button type="button" class="model-btn" data-system="${esc(s.id)}" title="Choose a model — current: ${esc(label)}">${esc(label)}</button></div>`;
  }

  function planMeters(plan) {
    const g = plan && plan.go;
    if (!g) return "";
    const one = (tag, label, mm) => {
      const raw = mm && mm.percent != null ? Number(mm.percent) : null;
      const pct = raw == null ? 0 : Math.max(0, Math.min(100, raw));
      const lim = !!(mm && mm.limited);
      return `<span class="meter-item${lim ? " limited" : ""}" title="Go ${label} window — ${raw != null ? Math.round(raw) + "% used" : "no data"}${lim ? " (limited)" : ""}"><span class="meter-tag">${tag}</span><span class="meter"><i style="width:${pct}%"></i></span><span class="meter-val">${raw != null ? Math.round(raw) + "%" : "—"}</span></span>`;
    };
    return `<div class="plan-row">
      <span class="row-k" title="OpenCode Go plan allowance: R = rolling, W = weekly, M = monthly">Go plan</span>
      <span class="meters">${one("R", "rolling", g.rolling)}${one("W", "weekly", g.weekly)}${one("M", "monthly", g.monthly)}</span>
    </div>`;
  }

  function statCell(label, value, title) {
    return `<div title="${esc(title || "")}"><dt>${esc(label)}</dt><dd>${value}</dd></div>`;
  }

  function harnessInfo(s) {
    const raw = String((s && s.harness) || "opencode");
    if (raw.startsWith("bridge:")) return { label: raw.slice(7), title: `CLI harness via eve-bridge (${raw.slice(7)})`, bridge: true };
    if (raw === "bridge") return { label: "bridge", title: "CLI harness via eve-bridge", bridge: true };
    return { label: raw, title: "Runs on OpenCode" };
  }

  function isBridgeLine(sid) {
    const s = (state.systems || []).find((x) => x.id === sid);
    return !!(s && harnessInfo(s).bridge);
  }

  function lineCard(s) {
    const h = harnessInfo(s);
    const u = ((state.stats || {}).by_system || {})[s.id] || null;
    const outN = u ? (u.answered_out || 0) + (u.failed_out || 0) : 0;
    const okPct = outN ? Math.round(((u.answered_out || 0) / outN) * 100) + "%" : "—";
    const tok = u ? (u.tokens_in || 0) + (u.tokens_out || 0) : 0;
    const cells = [
      statCell("Sent", u ? u.sent : "—", "Messages sent by this line"),
      statCell("Received", u ? u.received : "—", "Messages received by this line"),
      statCell("Answered", okPct, "Share of outbound messages that got an answer"),
      statCell("Avg reply", u && u.avg_latency_ms != null ? fmtLat(u.avg_latency_ms) : "—", "Average reply time of this line's replies"),
      statCell("Tokens", fmtTokens(tok), "Tokens spent answering (input + output)"),
      statCell("Spend", fmtCost(u && u.cost_usd), "Model cost for this line's replies"),
    ].join("");
    return `<article class="line-card${s.online ? "" : " offline"}">
      <header class="line-head">
        <span class="led ${s.online ? "on" : "off"}" title="${s.online ? "Online" : "Offline"}"></span>
        <h3 class="line-name">${esc(s.label || s.id)}<span class="line-id">${esc(s.id)}</span></h3>
        <span class="line-harness${h.bridge ? " bridge" : ""}" title="${esc(h.title)}">${esc(h.label)}</span>
        <span class="line-lat">${s.online ? (s.latency_ms != null ? s.latency_ms + " ms" : "online") : "offline"}</span>
      </header>
      <p class="line-intro">${esc(s.introduction || "")}</p>
      ${s.status ? `<p class="line-status">${esc(s.status)}</p>` : ""}
      <dl class="line-stats">${cells}</dl>
      ${planMeters(s.plan)}
      ${modelRow(s)}
      ${(s.tags || []).length ? `<div class="tags">${s.tags.slice(0, 6).map((t) => `<span class="tag">${esc(t)}</span>`).join("")}</div>` : ""}
    </article>`;
  }

  function renderSystems() {
    const sys = state.systems;
    const onlineN = sys.filter((s) => s.online).length;
    $("line-summary").textContent = sys.length ? `${onlineN} of ${sys.length} online` : "none";
    $("system-cards").innerHTML = sys.map(lineCard).join("") || `<div class="cards-empty">No lines registered yet.</div>`;
    const ls = $("link-status");
    if (!sys.length) { ls.className = "status-pill neutral"; ls.innerHTML = `<span class="dot"></span><span class="status-text">No lines</span>`; }
    else if (onlineN < sys.length) {
      const down = sys.length - onlineN;
      ls.className = "status-pill alarm";
      ls.innerHTML = `<span class="dot"></span><span class="status-text">${down} link${down > 1 ? "s" : ""} down</span>`;
    } else { ls.className = "status-pill healthy"; ls.innerHTML = `<span class="dot"></span><span class="status-text">All links nominal</span>`; }
    sys.forEach((s) => ensureModels(s.id));
  }

  // ---------------- searchable model picker ----------------
  function openPicker(sid) {
    if (!models.cache[sid]) { models.pendingSid = sid; ensureModels(sid); return; }
    const cache = models.cache[sid];
    picker.sid = sid;
    picker.query = "";
    picker.list = cache.models || [];
    picker.current = ((state.systems.find((x) => x.id === sid) || {}).model) || "";
    picker.def = cache.default || null;
    $("picker-title").textContent = `Model · ${sid}`;
    $("picker-search").value = "";
    $("model-picker").hidden = false;
    renderPickerList();
    setTimeout(() => { try { $("picker-search").focus(); } catch (e) {} }, 30);
  }

  function closePicker() {
    $("model-picker").hidden = true;
    picker.sid = null;
    models.pendingSid = null;
  }

  function renderPickerList() {
    const q = picker.query.trim().toLowerCase();
    const rows = [];
    if (!q || "default".includes(q) || String(picker.def || "").toLowerCase().includes(q)) {
      rows.push({ ref: "", name: "Default", sub: picker.def ? "instance default · " + picker.def : "harness default", current: picker.current === "" });
    }
    let matches = picker.list;
    if (q) {
      const parts = q.split(/\s+/);
      matches = picker.list.filter((m) => {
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
    const emptyBridge = !picker.list.length && isBridgeLine(picker.sid);
    $("picker-list").innerHTML = rows.length
      ? rows.map((r) => `<button type="button" class="pick-row${r.current ? " current" : ""}" data-ref="${esc(r.ref)}"><span class="pick-name">${r.current ? "● " : ""}${esc(r.name)}</span><span class="pick-sub">${esc(r.sub)}</span></button>`).join("")
      : emptyBridge
        ? `<div class="picker-empty">This bridge line didn't declare any models — start the bridge with <code>--models "a,b,c"</code> to make them selectable.</div>`
        : `<div class="picker-empty">No models match “${esc(picker.query)}”</div>`;
    $("picker-hint").textContent = emptyBridge
      ? "The harness will use its own default model"
      : q
        ? `${matches.length} match${matches.length === 1 ? "" : "es"}${matches.length > cap ? ` — showing first ${cap}` : ""} · Enter picks the first, Esc closes`
        : `${picker.list.length} models — type to search`;
  }

  async function chooseModel(sid, ref) {
    closePicker();
    try {
      const r = await fetch(`/api/models/${encodeURIComponent(sid)}`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ model: ref || "default" }),
      });
      const d = await r.json();
      if (d && d.ok) { delete models.cache[sid]; scheduleRefresh(60); }
    } catch (err) { /* ignore */ }
  }

  document.addEventListener("click", (e) => {
    const t = e.target;
    const btn = t && t.closest ? t.closest(".model-btn") : null;
    if (btn) { openPicker(btn.dataset.system); return; }
    if (t && t.id === "model-picker") { closePicker(); return; }
    const row = t && t.closest ? t.closest(".pick-row") : null;
    if (row && picker.sid) { chooseModel(picker.sid, row.dataset.ref); return; }
    if (t && t.id === "picker-close") closePicker();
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

  // ---------------- SVG switchboard graph ----------------
  function renderGraph() {
    const sys = state.systems;
    const sig = JSON.stringify(sys.map((s) => [s.id, s.label, s.online, s.latency_ms]));
    if (sig === state.graphSig) return;
    state.graphSig = sig;

    const svg = $("graph");
    const W = 800, H = 420, cx = W / 2, cy = H / 2 - 6;
    const n = sys.length;
    state.nodes = {};
    const pos = {};
    sys.forEach((s, i) => {
      let x, y;
      if (n === 1) { x = cx; y = cy; }
      else if (n === 2) { x = cx + (i === 0 ? -1 : 1) * 200; y = cy; }
      else {
        const a = -Math.PI / 2 + (i * 2 * Math.PI) / n;
        x = cx + Math.cos(a) * 285;
        y = cy + Math.sin(a) * 142;
      }
      pos[s.id] = { x, y };
      state.nodes[s.id] = { x, y };
    });

    let inner = `<defs>
      <radialGradient id="nodeFill" cx="50%" cy="38%" r="72%">
        <stop offset="0%" stop-color="#17324a"/><stop offset="100%" stop-color="#0c1826"/>
      </radialGradient>
      <filter id="pulseGlow" x="-150%" y="-150%" width="400%" height="400%">
        <feGaussianBlur stdDeviation="3.2" result="b"/><feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge>
      </filter>
    </defs>`;

    if (n) {
      inner += `<g class="deco" aria-hidden="true">
        <circle cx="${cx}" cy="${cy}" r="122"/><circle cx="${cx}" cy="${cy}" r="205"/>
        <line x1="${cx - 330}" y1="${cy}" x2="${cx + 330}" y2="${cy}"/>
        <line x1="${cx}" y1="${cy - 160}" x2="${cx}" y2="${cy + 160}"/>
      </g>`;
    }
    for (let i = 0; i < n; i++) for (let j = i + 1; j < n; j++) {
      const a = pos[sys[i].id], b = pos[sys[j].id];
      inner += `<line class="edge" x1="${a.x}" y1="${a.y}" x2="${b.x}" y2="${b.y}"/>`;
    }
    sys.forEach((s) => {
      const p = pos[s.id];
      const on = !!s.online;
      const sub = on ? (s.latency_ms != null ? s.latency_ms + " ms" : "online") : "offline";
      inner += `<g class="node ${on ? "online" : "offline"}" data-id="${esc(s.id)}">
        <circle class="node-halo" cx="${p.x}" cy="${p.y}" r="40"/>
        <circle class="node-ring" cx="${p.x}" cy="${p.y}" r="30"/>
        <circle class="node-core" cx="${p.x}" cy="${p.y}" r="5.5"/>
        <text class="node-label" x="${p.x}" y="${p.y + 52}">${esc(s.label || s.id)}</text>
        <text class="node-sub" x="${p.x}" y="${p.y + 68}">${esc(sub)}</text>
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
    c.setAttribute("r", "4.5");
    c.setAttribute("filter", "url(#pulseGlow)");
    c.style.fill = back ? "#55d6a0" : "#4cc3ff";
    svg.appendChild(c);
    const dx = b.x - a.x, dy = b.y - a.y, len = Math.hypot(dx, dy) || 1;
    const nx = -dy / len, ny = dx / len;
    const bend = 42 * (back ? -1 : 1);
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

  // ---------------- state / SSE ----------------
  function applyState(d) {
    state.systems = d.systems || [];
    state.stats = d.stats || {};
    state.recent = d.recent || [];
    state.started_at = d.started_at || state.started_at;
    const evs = d.events || [];
    evs.forEach(feedEvent);
    if (evs.length && evs[evs.length - 1].ts) state.lastTs = evs[evs.length - 1].ts;
    trimFeed();
    renderSystems();
    renderKpis();
    renderTraffic();
    renderReplies();
    renderRoutes();
    renderModels();
    renderLifetime();
    renderBoardMeta();
    renderGraph();
    renderFeed();
    tickClock();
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
    if (ev.type === "hello") { scheduleRefresh(40); return; }
    if (ev.ts) state.lastTs = ev.ts;
    feedEvent(ev);
    trimFeed();
    renderFeed();
    renderBoardMeta();
    if (ev.type === "message.sent") pulse(ev.from_sys, ev.to_sys, false);
    if (ev.type === "message.reply") pulse(ev.to_sys, ev.from_sys, true);
    if (ev.type === "line.model") { delete models.cache[ev.system]; scheduleRefresh(80); return; }
    if (ev.type === "registry.registered" || ev.type === "registry.updated" || ev.type === "registry.removed") { delete models.cache[ev.system]; }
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
