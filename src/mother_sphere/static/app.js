(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);

  const state = { systems: [], stats: {}, recent: [], started_at: null, lastTs: null, timezone: "" };

  // ---------------- display timezone / timestamp formatting ----------------
  // Stored timestamps are UTC ISO strings. Display uses MOTHER_SPHERE_TIMEZONE when set
  // (state.timezone) and otherwise the browser's local timezone.
  const BROWSER_TZ = (() => {
    try { return Intl.DateTimeFormat().resolvedOptions().timeZone || ""; } catch (e) { return ""; }
  })();
  const timeFmt = { key: null, clock: null, full: null, date: null, reset: null, zone: null };

  /** Effective display timezone: configured override or browser local. */
  function effectiveTz() { return state.timezone || BROWSER_TZ || undefined; }

  /** Rebuild Intl formatters when the effective timezone changes (invalid names fall back to local). */
  function syncTimeFmt() {
    const tz = effectiveTz();
    const key = tz || "";
    if (timeFmt.key === key) return;
    timeFmt.key = key;
    const zoneOpt = tz ? { timeZone: tz } : {};
    const mk = (locale, opts) => {
      try { return new Intl.DateTimeFormat(locale, { ...opts, ...zoneOpt }); }
      catch (e) { return new Intl.DateTimeFormat(locale, opts); }
    };
    timeFmt.clock = mk("en-CA", { hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" });
    timeFmt.full = mk("en-CA", { year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" });
    timeFmt.date = mk("en-CA", { year: "numeric", month: "2-digit", day: "2-digit" });
    timeFmt.reset = mk("en-CA", { weekday: "short", hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
    timeFmt.zone = mk(undefined, { timeZoneName: "short" });
  }

  /** Parse an ISO timestamp (or Date) into a valid Date, or null. */
  function toDate(v) {
    if (v instanceof Date) return isNaN(v.getTime()) ? null : v;
    if (!v) return null;
    const d = new Date(v);
    return isNaN(d.getTime()) ? null : d;
  }

  /** Map Intl.DateTimeFormat parts by type. */
  function dateParts(d, fmt) {
    const out = {};
    for (const p of fmt.formatToParts(d)) if (p.type !== "literal") out[p.type] = p.value;
    return out;
  }

  /** Short timezone label for the effective zone (e.g. IST or GMT+5:30). */
  function tzLabel(d) {
    const date = toDate(d) || new Date();
    syncTimeFmt();
    try {
      const p = timeFmt.zone.formatToParts(date).find((x) => x.type === "timeZoneName");
      return p ? p.value : "";
    } catch (e) { return ""; }
  }

  /** HH:MM:SS in the effective display timezone (empty fallback for missing timestamps). */
  function fmtClock(v, fallback = "") {
    const d = toDate(v);
    if (!d) return fallback;
    syncTimeFmt();
    const p = dateParts(d, timeFmt.clock);
    return `${p.hour}:${p.minute}:${p.second}`;
  }

  /** YYYY-MM-DD in the effective display timezone. */
  function fmtDate(v) {
    const d = toDate(v);
    if (!d) return "";
    syncTimeFmt();
    const p = dateParts(d, timeFmt.date);
    return `${p.year}-${p.month}-${p.day}`;
  }

  /** YYYY-MM-DD HH:MM:SS + zone label in the effective display timezone ("—" when missing). */
  function fmtDateTime(v) {
    const d = toDate(v);
    if (!d) return "—";
    syncTimeFmt();
    const p = dateParts(d, timeFmt.full);
    const label = tzLabel(d);
    return `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute}:${p.second}${label ? " " + label : ""}`;
  }

  /** "Weekday HH:MM" reset time in the effective display timezone ("—" when missing). */
  function fmtReset(v) {
    const d = toDate(v);
    if (!d) return "—";
    syncTimeFmt();
    return timeFmt.reset.format(d);
  }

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
  const fmtBytes = (n) => {
    n = Number(n || 0);
    if (n >= 1048576) return (n / 1048576).toFixed(1) + " MB";
    if (n >= 1024) return (n / 1024).toFixed(1) + " KB";
    return n + " B";
  };

  // ---------------- site tooltips (every tooltip is rendered by the page itself) ----------------
  // Any element with data-tip="..." gets a styled floating tooltip (hover after a short delay,
  // immediate on keyboard focus) instead of the browser's native title tooltip.
  const tip = { el: null, timer: null, target: null, pending: null };

  /** Hide the site tooltip and clear its timer / ARIA wiring. */
  function hideTip() {
    if (tip.timer) { clearTimeout(tip.timer); tip.timer = null; }
    tip.pending = null;
    if (tip.target) {
      try { tip.target.removeAttribute("aria-describedby"); } catch (e) { /* detached */ }
      tip.target = null;
    }
    if (tip.el) tip.el.hidden = true;
  }

  /**
   * Show #tip for an element with data-tip: positioned above (or below when there is no
   * room), clamped to the viewport, and wired with aria-describedby.
   */
  function showTip(target) {
    if (!tip.el) tip.el = $("tip");
    const text = target.getAttribute("data-tip");
    if (!text || !tip.el) return;
    tip.pending = null;
    tip.target = target;
    const el = tip.el;
    el.textContent = text;
    el.hidden = false;
    const r = target.getBoundingClientRect();
    const vw = window.innerWidth, vh = window.innerHeight;
    const tw = el.offsetWidth, th = el.offsetHeight;
    const below = r.top - th - 10 < 6;
    let x = r.left + r.width / 2 - tw / 2;
    x = Math.max(6, Math.min(vw - tw - 6, x));
    let y = below ? r.bottom + 10 : r.top - th - 10;
    y = Math.max(6, Math.min(vh - th - 6, y));
    el.classList.toggle("below", below);
    el.classList.toggle("above", !below);
    el.style.left = Math.round(x) + "px";
    el.style.top = Math.round(y) + "px";
    target.setAttribute("aria-describedby", "tip");
  }

  /** Delay showing the tooltip for a hovered element (cancelled if hover moves on). */
  function scheduleTip(target, delay) {
    if (tip.timer) clearTimeout(tip.timer);
    tip.pending = target;
    tip.timer = setTimeout(() => {
      tip.timer = null;
      if (tip.pending === target) showTip(target);
    }, delay);
  }

  const tipTargetOf = (e) => (e.target && e.target.closest ? e.target.closest("[data-tip]") : null);

  document.addEventListener("mouseover", (e) => {
    const t = tipTargetOf(e);
    if (!t || t === tip.target || t === tip.pending) return;
    hideTip();
    scheduleTip(t, 320);
  });
  document.addEventListener("mouseout", (e) => {
    const t = tipTargetOf(e);
    if (!t) return;
    if (e.relatedTarget && t.contains(e.relatedTarget)) return;
    if (t === tip.target || t === tip.pending) hideTip();
  });
  document.addEventListener("focusin", (e) => {
    const t = tipTargetOf(e);
    if (!t) return;
    if (tip.timer) { clearTimeout(tip.timer); tip.timer = null; }
    if (t !== tip.target) showTip(t);
  });
  document.addEventListener("focusout", () => hideTip());
  document.addEventListener("mousedown", () => hideTip());
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") hideTip(); });
  window.addEventListener("scroll", () => hideTip(), true);
  window.addEventListener("resize", () => hideTip());

  // ---------------- clock / uptime ----------------
  /** Tick the header clock and uptime display (called every second). */
  function tickClock() {
    $("clock").textContent = fmtClock(new Date());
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

  /**
   * Format a registry / presence / status / line.model / notify event as a system feed row
   * (null for events that are not shown as system rows).
   */
  function sysRow(ev) {
    const t = fmtClock(ev.ts);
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

  /**
   * Fold one event into the activity feed: message.sent creates a row, reply / failed /
   * timeout update it; other events become system rows.
   */
  function feedEvent(ev) {
    const t = fmtClock(ev.ts);
    if (ev.type === "message.sent") {
      const key = "m:" + ev.message_id;
      if (feed.byKey.has(key)) return;
      const row = { key, mid: ev.message_id, kind: "msg", t, from: ev.from_sys, to: ev.to_sys, status: "pending",
                    preview: ev.preview || "", reply: "", latency: null, delayed: false, error: null };
      feed.rows.unshift(row);
      feed.byKey.set(key, row);
      return;
    }
    if (ev.type === "message.reply") {
      const key = "m:" + ev.message_id;
      let row = feed.byKey.get(key);
      if (!row) {
        row = { key, mid: ev.message_id, kind: "msg", t, from: ev.from_sys, to: ev.to_sys, status: "answered",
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
        row = { key, mid: ev.message_id, kind: "msg", t, from: ev.from_sys, to: ev.to_sys, status: "pending",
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

  /** Cap the activity feed at 120 rows and drop evicted keys. */
  function trimFeed() {
    while (feed.rows.length > 120) {
      const r = feed.rows.pop();
      feed.byKey.delete(r.key);
    }
  }

  /**
   * Render the activity feed (max 120 rows): one row per message with a status glyph, or a
   * system row.
   */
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
      return `<div class="feed-row msg ${r.status}" data-mid="${esc(r.mid || "")}" data-tip="Click to view the full message">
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
  /** Render the KPI strip from state.stats. */
  function renderKpis() {
    const st = state.stats || {};
    $("k-today").textContent = st.messages_today ?? 0;
    const kpiToday = $("k-today") && $("k-today").closest(".kpi");
    if (kpiToday) {
      const zone = tzLabel();
      kpiToday.setAttribute("data-tip", `Messages created today${zone ? ` (${zone})` : ""} — click to list them`);
    }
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
  /** Render the 24 h traffic histogram and its peak/total meta line. */
  function renderTraffic() {
    const hourly = (state.stats || {}).hourly || [];
    const counts = hourly.map((h) => h.count || 0);
    const peak = Math.max(1, ...counts);
    const total = counts.reduce((a, b) => a + b, 0);
    $("traffic-peak").textContent = hourly.length ? `${total} in 24 h · peak ${peak}/h` : "";
    const zone = tzLabel();
    $("traffic-bars").innerHTML = hourly.map((h) => {
      const c = h.count || 0;
      const pct = Math.round((c / peak) * 100);
      // Buckets arrive as wall-clock hours in the effective display timezone.
      const when = esc(String(h.hour || "").replace("T", " ")) + ":00";
      return `<div class="bar${c ? "" : " zero"}" style="height:${Math.max(2, pct)}%" data-tip="${when}${zone ? " " + esc(zone) : ""} — ${c} message${c === 1 ? "" : "s"}"></div>`;
    }).join("");
  }

  /** Render the last 14 reply latencies as bars with max/median meta. */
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
          const tip = `${fmtClock(m.created_at)} · ${m.from} → ${m.to} · ${fmtLat(m.latency_ms)}`;
          return `<div class="bar" style="height:${Math.max(3, pct)}%" data-tip="${esc(tip)}"></div>`;
        }).join("")
      : `<div class="chart-empty">No answered messages yet</div>`;
  }

  /** Number of routes whose two endpoint lines both still exist. */
  function liveRouteCount() {
    const live = new Set((state.systems || []).map((s) => s.id));
    return Object.values((state.stats || {}).by_route || {})
      .filter((r) => { const p = String(r.route || "").split(" ⇄ "); return p.length === 2 && live.has(p[0]) && live.has(p[1]); }).length;
  }

  /** Render the per-model usage chips (with tooltips) in the Lines footer. */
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
      return `<span class="mu-chip" data-model="${esc(key)}" data-tip="${esc(tip)} · click for details"><b>${esc(mid)}</b><span class="mu-n">${m.calls}×</span></span>`;
    }).join("");
  }

  /** Render the lifetime ledger facts (clicking a fact opens the Statistics modal). */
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
    $("lifetime").innerHTML = facts.map(([k, v, t]) => `<div data-tip="${esc(t)}"><dt>${esc(k)}</dt><dd>${v}</dd></div>`).join("");
  }

  /** Update the board header meta: line count, live route count, last activity time. */
  function renderBoardMeta() {
    const sys = state.systems || [];
    const routes = liveRouteCount();
    const parts = [];
    if (sys.length) parts.push(`${sys.length} line${sys.length === 1 ? "" : "s"}`);
    if (routes) parts.push(`${routes} route${routes === 1 ? "" : "s"}`);
    parts.push(state.lastTs ? `last activity ${fmtClock(state.lastTs, "—")}` : "no activity yet");
    $("board-meta").textContent = parts.join(" · ");
  }

  // ---------------- line cards ----------------
  const models = { cache: {}, loading: {}, pendingSid: null };
  const picker = { sid: null, query: "", list: [], current: "", def: null };

  /** Lazily fetch and cache a line's model catalog (/api/models/{id}). */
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

  /** Human label for a line's current model selection ('Default · …' when unset). */
  function modelLabel(s) {
    const cache = models.cache[s.id];
    if (s.model) {
      const m = cache && cache.models.find((x) => x.ref === s.model);
      return m ? `${m.name} · ${m.provider}` : s.model;
    }
    return "Default" + (cache && cache.default ? " · " + cache.default : "");
  }

  /** Markup for the Model button row (fetches the catalog lazily). */
  function modelRow(s) {
    ensureModels(s.id);
    const label = modelLabel(s);
    return `<div class="model-row"><span class="model-k">Model</span><button type="button" class="model-btn" data-system="${esc(s.id)}" data-tip="Choose a model — current: ${esc(label)}">${esc(label)}</button></div>`;
  }

  /** Markup for the OpenCode Go plan meters (R/W/M); empty for lines without meters. */
  function planMeters(plan) {
    const g = plan && plan.go;
    if (!g) return "";
    const one = (tag, label, mm) => {
      const raw = mm && mm.percent != null ? Number(mm.percent) : null;
      const pct = raw == null ? 0 : Math.max(0, Math.min(100, raw));
      const lim = !!(mm && mm.limited);
      return `<span class="meter-item${lim ? " limited" : ""}" data-tip="Go ${label} window — ${raw != null ? Math.round(raw) + "% used" : "no data"}${lim ? " (limited)" : ""}"><span class="meter-tag">${tag}</span><span class="meter"><i style="width:${pct}%"></i></span><span class="meter-val">${raw != null ? Math.round(raw) + "%" : "—"}</span></span>`;
    };
    return `<div class="plan-row">
      <span class="row-k" data-tip="OpenCode Go plan allowance: R = rolling, W = weekly, M = monthly">Go plan</span>
      <span class="meters">${one("R", "rolling", g.rolling)}${one("W", "weekly", g.weekly)}${one("M", "monthly", g.monthly)}</span>
    </div>`;
  }

  /** One tooltip-carrying cell for the expanded line card's stats grid. */
  function statCell(label, value, title) {
    return `<div data-tip="${esc(title || "")}"><dt>${esc(label)}</dt><dd>${value}</dd></div>`;
  }

  /** Display info for a line's harness: short label, tooltip title, bridge flag. */
  function harnessInfo(s) {
    const raw = String((s && s.harness) || "opencode");
    if (raw.startsWith("bridge:")) return { label: raw.slice(7), title: `CLI harness via sphere-bridge (${raw.slice(7)})`, bridge: true };
    if (raw === "bridge") return { label: "bridge", title: "CLI harness via sphere-bridge", bridge: true };
    return { label: raw, title: "Runs on OpenCode" };
  }

  /** True when the system id belongs to a bridge line. */
  function isBridgeLine(sid) {
    const s = (state.systems || []).find((x) => x.id === sid);
    return !!(s && harnessInfo(s).bridge);
  }

  const openCards = new Set(); // collapsed by default — click a line to expand its details

  /** Expand or collapse a line card and re-render the line list. */
  function toggleLineCard(sid) {
    if (openCards.has(sid)) openCards.delete(sid); else openCards.add(sid);
    renderSystems();
  }

  /**
   * Markup for one line card: collapsed (header + brief stats) or expanded (intro, stats,
   * Go meters, model button, tags).
   */
  function lineCard(s) {
    const h = harnessInfo(s);
    const open = openCards.has(s.id);
    const u = ((state.stats || {}).by_system || {})[s.id] || null;
    const outN = u ? (u.answered_out || 0) + (u.failed_out || 0) : 0;
    const okPct = outN ? Math.round(((u.answered_out || 0) / outN) * 100) + "%" : "—";
    const tok = u ? (u.tokens_in || 0) + (u.tokens_out || 0) : 0;
    const avgTxt = u && u.avg_latency_ms != null ? fmtLat(u.avg_latency_ms) : "—";
    const head = `<div class="line-head line-toggle" role="button" tabindex="0" aria-expanded="${open}" data-toggle="${esc(s.id)}" data-tip="${open ? "Collapse" : "Expand"} ${esc(s.label || s.id)}">
        <span class="led ${s.online ? "on" : "off"}" data-tip="Line is ${s.online ? "online" : "offline"}"></span>
        <h3 class="line-name"><span class="line-label">${esc(s.label || s.id)}</span>${open ? `<span class="line-id">${esc(s.id)}</span>` : ""}</h3>
        <span class="line-harness${h.bridge ? " bridge" : ""}" data-tip="${esc(h.title)}">${esc(h.label)}</span>
        <span class="line-lat">${s.online ? (s.latency_ms != null ? s.latency_ms + " ms" : "online") : "offline"}</span>
        <button type="button" class="line-info" data-line-info="${esc(s.id)}" data-tip="Full details" aria-label="Full details">i</button>
        <span class="line-chev" aria-hidden="true">▾</span>
      </div>`;
    let body;
    if (open) {
      const cells = [
        statCell("Sent", u ? u.sent : "—", "Messages sent by this line"),
        statCell("Received", u ? u.received : "—", "Messages received by this line"),
        statCell("Answered", okPct, "Share of outbound messages that got an answer"),
        statCell("Avg reply", avgTxt, "Average reply time of this line's replies"),
        statCell("Tokens", fmtTokens(tok), "Tokens spent answering (input + output)"),
        statCell("Spend", fmtCost(u && u.cost_usd), "Model cost for this line's replies"),
      ].join("");
      body = `<p class="line-intro">${esc(s.introduction || "")}</p>
        ${s.status ? `<p class="line-status">${esc(s.status)}</p>` : ""}
        <dl class="line-stats">${cells}</dl>
        ${planMeters(s.plan)}
        ${modelRow(s)}
        ${(s.tags || []).length ? `<div class="tags">${s.tags.slice(0, 6).map((t) => `<span class="tag">${esc(t)}</span>`).join("")}</div>` : ""}`;
    } else {
      const line1 = s.status
        ? `<p class="line-status line-status-inline">${esc(s.status)}</p>`
        : `<p class="line-intro line-intro-inline">${esc(s.introduction || "")}</p>`;
      body = `${line1}
        <div class="line-brief" data-tip="Sent · Received · Answered · Avg reply — click the line for the full card">
          <span><b>${u ? u.sent || 0 : 0}</b> sent</span>
          <span><b>${u ? u.received || 0 : 0}</b> recv</span>
          <span><b>${okPct}</b> answered</span>
          <span><b>${avgTxt}</b> avg reply</span>
        </div>`;
    }
    return `<article class="line-card${s.online ? "" : " offline"}${open ? " open" : ""}">
      ${head}
      ${body}
    </article>`;
  }

  /** Render the line cards, the header status pill and the line summary; warm model caches. */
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
    if (tip.target && !document.body.contains(tip.target)) hideTip();
  }

  // ---------------- searchable model picker ----------------
  /** Open the model picker for a line (loads its catalog first if needed). */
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

  /** Close the model picker. */
  function closePicker() {
    $("model-picker").hidden = true;
    picker.sid = null;
    models.pendingSid = null;
  }

  /** Filter and render the picker rows for the current search query; marks the current selection. */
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

  /** POST the chosen model for a line and refresh the snapshot. */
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

  // ---------------- detail modals (activity message / line / model / statistics) ----------------
  /** Open the detail modal with a title and body HTML. */
  function openDetail(title, html) {
    $("detail-title").textContent = title;
    const body = $("detail-body");
    body.innerHTML = html;
    body.scrollTop = 0;
    $("detail").hidden = false;
    hideTip();
  }

  /** Close the detail modal and clear its body. */
  function closeDetail() {
    $("detail").hidden = true;
    $("detail-body").innerHTML = "";
  }

  const dmKv = (label, value, mono) => `<div><dt>${esc(label)}</dt><dd${mono ? ' class="mono"' : ""}>${value}</dd></div>`;
  const dmChip = (st) => {
    const cls = st === "answered" ? "ok" : st === "failed" ? "bad" : (st === "awaiting" || st === "delivered" || st === "created") ? "warn" : "";
    const label = st === "awaiting" ? "awaiting reply" : st === "delivered" ? "delivered" : st === "created" ? "pending" : st;
    return `<span class="dm-chip ${cls}">${esc(label || "?")}</span>`;
  };
  const dmMsgRow = (m) => `<div class="dm-row" data-mid="${esc(m.id)}">
      <span class="dm-t">${esc(fmtClock(m.created_at))}</span>
      <span class="dm-r">${esc(m.from)} → ${esc(m.to)}</span>
      <span class="dm-x">${esc((m.state || "").replace("delivered", "sent"))}${m.error ? " · " + esc(m.error) : ""} · ${esc(cut(m.reply || m.text || "", 80))}</span>
    </div>`;
  const dmFilesHtml = (files) => (files && files.length)
    ? `<div class="dm-files">${files.map((f) => {
        const href = f.url || ("/api/files/" + encodeURIComponent(f.id || ""));
        return `<a class="dm-file" href="${esc(href)}" target="_blank" rel="noopener">${esc(f.name || f.id || "file")}</a><span class="dm-file-meta">${esc(f.mime || "application/octet-stream")} · ${esc(fmtBytes(f.size))}</span>`;
      }).join("")}</div>`
    : "";

  /** Full CDR modal markup for one message: chips, fields grid, full sent text and reply. */
  function renderMessageHtml(m) {
    const tok = (x) => (x == null ? "—" : String(x));
    let html = `<div class="dm-top">${dmChip(m.state)}<span class="dm-chip">${esc(m.delivery || "steer")}</span>${m.depth ? `<span class="dm-chip">depth ${m.depth}</span>` : ""}${m.async_reply ? `<span class="dm-chip info">async reply</span>` : ""}${m.model ? `<span class="dm-chip info">${esc(m.model)}</span>` : ""}</div>`;
    html += `<div class="dm-sec">Details</div><dl class="dm-grid">
      ${dmKv("Message ID", esc(m.id), true)}
      ${dmKv("Thread", esc(m.thread_id), true)}
      ${dmKv("From", esc(m.from))}
      ${dmKv("To", esc(m.to))}
      ${dmKv("Created", fmtDateTime(m.created_at))}
      ${dmKv("Delivered", fmtDateTime(m.delivered_at))}
      ${dmKv("Answered", fmtDateTime(m.answered_at))}
      ${dmKv("Reply latency", m.latency_ms != null ? fmtLat(m.latency_ms) : "—")}
      ${dmKv("Delivery time (PDD)", m.delivery_ms != null ? fmtLat(m.delivery_ms) : "—")}
      ${dmKv("Tokens in / out", `${tok(m.tokens_in)} / ${tok(m.tokens_out)}`)}
      ${dmKv("Reasoning / cache read", `${tok(m.reasoning_tokens)} / ${tok(m.cache_read)}`)}
      ${dmKv("Cost", fmtCost(m.cost_usd))}
      ${m.error_code ? dmKv("Error", `${esc(m.error_code)}${m.error_text ? " — " + esc(m.error_text) : ""}`) : ""}
    </dl>`;
    html += `<div class="dm-sec">Sent message</div><div class="dm-text">${esc(m.text || "(empty)")}</div>`;
    if ((m.files || []).length) html += `<div class="dm-sec">Attachments</div>${dmFilesHtml(m.files)}`;
    if (m.reply) {
      html += `<div class="dm-sec">Reply</div><div class="dm-text">${esc(m.reply)}</div>`;
    } else {
      const why = m.state === "awaiting" ? "No reply yet — the line may still be working."
        : m.state === "failed" ? "No reply — the call failed." : m.state === "answered" ? "(empty reply)" : "Not answered yet.";
      html += `<div class="dm-sec">Reply</div><div class="dm-note">${esc(why)}</div>`;
    }
    if ((m.reply_files || []).length) html += `<div class="dm-sec">Reply attachments</div>${dmFilesHtml(m.reply_files)}`;
    return html;
  }

  /** Fetch the full CDR row for a message id and open the message modal. */
  async function openMessageModal(mid) {
    if (!mid) return;
    openDetail("Message " + mid, `<div class="dm-note">Loading…</div>`);
    let d = null;
    try {
      const r = await fetch(`/api/message/${encodeURIComponent(mid)}`, { cache: "no-store" });
      d = await r.json();
    } catch (e) {
      openDetail("Message " + mid, `<div class="dm-note">Could not load the message (${esc(String(e))}).</div>`);
      return;
    }
    if (!d || !d.ok) {
      openDetail("Message " + mid, `<div class="dm-note">${esc((d && (d.detail || d.error)) || "Message not found.")}</div>`);
      return;
    }
    const m = d.message;
    openDetail(`${m.from} → ${m.to}`, renderMessageHtml(m));
  }

  /**
   * Open the line detail modal: intro, status, traffic, model, Go plan table, registry
   * info, tags and the line's recent messages.
   */
  function openLineModal(sid) {
    const s = (state.systems || []).find((x) => x.id === sid);
    if (!s) return;
    const u = ((state.stats || {}).by_system || {})[sid] || null;
    const h = harnessInfo(s);
    const outN = u ? (u.answered_out || 0) + (u.failed_out || 0) : 0;
    const okPct = outN ? Math.round(((u.answered_out || 0) / outN) * 100) + "%" : "—";
    const tokIn = u ? u.tokens_in || 0 : 0;
    const tokOut = u ? u.tokens_out || 0 : 0;
    let html = `<div class="dm-top"><span class="dm-chip${s.online ? " ok" : " bad"}">${s.online ? "online" : "offline"}</span><span class="dm-chip${h.bridge ? " info" : ""}">${esc(h.label)}</span><span class="dm-chip">${esc(s.id)}</span>${s.latency_ms != null ? `<span class="dm-chip">${s.latency_ms} ms</span>` : ""}</div>`;
    html += `<div class="dm-sec">Introduction</div><div class="dm-text">${esc(s.introduction || "(no introduction)")}</div>`;
    if (s.status) html += `<div class="dm-sec">Status line</div><div class="dm-text">${esc(s.status)}</div>`;
    html += `<div class="dm-sec">Traffic</div><dl class="dm-grid">
      ${dmKv("Sent", u ? u.sent : "—")}
      ${dmKv("Received", u ? u.received : "—")}
      ${dmKv("Answered out", `${okPct}${outN ? ` (${u.answered_out || 0}/${outN})` : ""}`)}
      ${dmKv("Failed out", u ? u.failed_out || 0 : "—")}
      ${dmKv("Avg reply", u && u.avg_latency_ms != null ? fmtLat(u.avg_latency_ms) : "—")}
      ${dmKv("Tokens", `${fmtTokens(tokIn + tokOut)} (${fmtTokens(tokIn)} in / ${fmtTokens(tokOut)} out)`)}
      ${dmKv("Spend", fmtCost(u && u.cost_usd))}
    </dl>`;
    html += `<div class="dm-sec">Model</div><div class="model-row"><span class="model-k">Current</span><button type="button" class="model-btn" data-system="${esc(s.id)}" data-tip="Choose a model — current: ${esc(modelLabel(s))}">${esc(modelLabel(s))}</button></div>`;
    const g = s.plan && s.plan.go;
    if (g) {
      const row = (tag, label, mm) => {
        if (!mm) return "";
        const pctVal = mm.percent != null ? Math.round(Number(mm.percent)) + "%" : "—";
        let reset = "—";
        if (mm.resetsAt) reset = fmtReset(mm.resetsAt);
        return `<tr><td>${tag} · ${label}</td><td>${pctVal}${mm.limited ? " (limited)" : ""}</td><td>resets ${esc(reset)}</td></tr>`;
      };
      html += `<div class="dm-sec">OpenCode Go plan</div><div class="dm-tablewrap"><table class="dm-table"><thead><tr><th>Window</th><th>Used</th><th>Reset</th></tr></thead><tbody>${row("R", "rolling", g.rolling)}${row("W", "weekly", g.weekly)}${row("M", "monthly", g.monthly)}</tbody></table></div>`;
    }
    html += `<div class="dm-sec">Registry</div><dl class="dm-grid">
      ${dmKv("Registered", fmtDateTime(s.registered_at))}
      ${dmKv("Last seen", fmtDateTime(s.last_seen_at))}
      ${dmKv("Version", esc(s.oc_version || "—"))}
      ${dmKv("Label", esc(s.label || s.id))}
    </dl>`;
    if ((s.tags || []).length) html += `<div class="dm-sec">Tags</div><div class="tags">${s.tags.map((t) => `<span class="tag">${esc(t)}</span>`).join("")}</div>`;
    const rec = (state.recent || []).filter((m) => m.from === s.id || m.to === s.id).slice(0, 8);
    if (rec.length) html += `<div class="dm-sec">Recent messages</div><div class="dm-rows">${rec.map(dmMsgRow).join("")}</div>`;
    openDetail(s.label || s.id, html);
  }

  /** Open the model usage modal for a model ref (by_model entry) with recent replies. */
  function openModelModal(key) {
    const st = state.stats || {};
    const m = (st.by_model || {})[key];
    if (!m) return;
    const idx = key.indexOf("/");
    const prov = idx > 0 ? key.slice(0, idx) : "";
    const mid = idx > 0 ? key.slice(idx + 1) : key;
    const tokIn = m.tokens_in || 0;
    const tokOut = m.tokens_out || 0;
    const total = st.answered || 0;
    const share = total ? Math.round(((m.calls || 0) / total) * 100) + "%" : "—";
    const avgTok = m.calls ? Math.round((tokIn + tokOut) / m.calls) : 0;
    let html = `<div class="dm-top"><span class="dm-chip info">${esc(key)}</span>${prov ? `<span class="dm-chip">${esc(prov)}</span>` : ""}</div>`;
    html += `<div class="dm-sec">Usage</div><dl class="dm-grid">
      ${dmKv("Model ref", esc(key), true)}
      ${dmKv("Replies", m.calls || 0)}
      ${dmKv("Share of answered", share)}
      ${dmKv("Tokens in", fmtTokens(tokIn))}
      ${dmKv("Tokens out", fmtTokens(tokOut))}
      ${dmKv("Tokens total", fmtTokens(tokIn + tokOut))}
      ${dmKv("Avg tokens / reply", fmtTokens(avgTok))}
      ${dmKv("Spend", fmtCost(m.cost_usd))}
    </dl>`;
    const rec = (state.recent || []).filter((x) => x.model === key).slice(0, 10);
    if (rec.length) html += `<div class="dm-sec">Recent replies on this model</div><div class="dm-rows">${rec.map(dmMsgRow).join("")}</div>`;
    openDetail("Model · " + mid, html);
  }

  /**
   * Open the full Statistics modal: calls, latency, tokens & spend, routes/lines/models
   * tables and 24 h totals.
   */
  function openStatsModal() {
    const st = state.stats || {};
    const pct = (a, b) => (b ? Math.round((a / b) * 100) + "%" : "—");
    const zone = tzLabel();
    let html = `<div class="dm-sec">Calls</div><dl class="dm-grid">
      ${dmKv("Messages total", st.messages_total ?? "—")}
      ${dmKv(`Today${zone ? ` (${zone})` : ""}`, st.messages_today ?? "—")}
      ${dmKv("Threads", st.threads ?? "—")}
      ${dmKv("Answered", st.answered ?? "—")}
      ${dmKv("Failed", st.failed ?? "—")}
      ${dmKv("Awaiting reply", st.awaiting ?? "—")}
      ${dmKv("In flight", st.in_flight ?? "—")}
      ${dmKv("ASR", st.asr != null ? Math.round(st.asr * 100) + "%" : "—")}
    </dl>`;
    html += `<div class="dm-sec">Latency</div><dl class="dm-grid">
      ${dmKv("Avg reply (ACD)", st.avg_latency_ms != null ? fmtLat(st.avg_latency_ms) : "—")}
      ${dmKv("P50", st.p50_latency_ms != null ? fmtLat(st.p50_latency_ms) : "—")}
      ${dmKv("P95", st.p95_latency_ms != null ? fmtLat(st.p95_latency_ms) : "—")}
      ${dmKv("Max", st.max_latency_ms != null ? fmtLat(st.max_latency_ms) : "—")}
      ${dmKv("Avg delivery (PDD)", st.avg_delivery_ms != null ? fmtLat(st.avg_delivery_ms) : "—")}
      ${dmKv("Waiting time", `${Number(st.minutes_of_use || 0).toFixed(1)} min`)}
    </dl>`;
    html += `<div class="dm-sec">Tokens &amp; spend</div><dl class="dm-grid">
      ${dmKv("Total tokens", fmtTokens(st.total_tokens || 0))}
      ${dmKv("Input", (st.total_input_tokens || 0).toLocaleString())}
      ${dmKv("Output", (st.total_output_tokens || 0).toLocaleString())}
      ${dmKv("Reasoning", (st.total_reasoning_tokens || 0).toLocaleString())}
      ${dmKv("Cache read", (st.total_cache_read_tokens || 0).toLocaleString())}
      ${dmKv("Cache write", (st.total_cache_write_tokens || 0).toLocaleString())}
      ${dmKv("Spend", fmtCost(st.total_cost_usd))}
    </dl>`;
    const live = new Set((state.systems || []).map((s) => s.id));
    const routes = Object.values(st.by_route || {})
      .filter((r) => { const p = String(r.route || "").split(" ⇄ "); return p.length === 2 && live.has(p[0]) && live.has(p[1]); })
      .sort((a, b) => (b.calls || 0) - (a.calls || 0));
    if (routes.length) {
      html += `<div class="dm-sec">Routes</div><div class="dm-tablewrap"><table class="dm-table"><thead><tr><th>Route</th><th>Calls</th><th>Answered</th><th>Failed</th><th>ASR</th><th>Avg reply</th></tr></thead><tbody>${
        routes.map((r) => `<tr><td>${esc(r.route)}</td><td>${r.calls}</td><td>${r.answered}</td><td>${r.failed || 0}</td><td>${pct(r.answered || 0, r.calls || 0)}</td><td>${r.avg_latency_ms != null ? fmtLat(r.avg_latency_ms) : "—"}</td></tr>`).join("")
      }</tbody></table></div>`;
    }
    const sys = Object.entries(st.by_system || {}).sort((a, b) => ((b[1].sent + b[1].received) || 0) - ((a[1].sent + a[1].received) || 0));
    if (sys.length) {
      html += `<div class="dm-sec">Lines</div><div class="dm-tablewrap"><table class="dm-table"><thead><tr><th>Line</th><th>Sent</th><th>Recv</th><th>Ans out</th><th>Avg reply</th><th>Tokens</th><th>Spend</th></tr></thead><tbody>${
        sys.map(([id, u]) => {
          const outN = (u.answered_out || 0) + (u.failed_out || 0);
          return `<tr><td>${esc(id)}</td><td>${u.sent || 0}</td><td>${u.received || 0}</td><td>${outN ? Math.round(((u.answered_out || 0) / outN) * 100) + "%" : "—"}</td><td>${u.avg_latency_ms != null ? fmtLat(u.avg_latency_ms) : "—"}</td><td>${fmtTokens((u.tokens_in || 0) + (u.tokens_out || 0))}</td><td>${fmtCost(u.cost_usd)}</td></tr>`;
        }).join("")
      }</tbody></table></div>`;
    }
    const mods = Object.entries(st.by_model || {}).sort((a, b) => (b[1].calls || 0) - (a[1].calls || 0));
    if (mods.length) {
      html += `<div class="dm-sec">Models</div><div class="dm-tablewrap"><table class="dm-table"><thead><tr><th>Model</th><th>Calls</th><th>Tokens in</th><th>Tokens out</th><th>Spend</th></tr></thead><tbody>${
        mods.map(([key, m]) => `<tr><td>${esc(key)}</td><td>${m.calls || 0}</td><td>${fmtTokens(m.tokens_in || 0)}</td><td>${fmtTokens(m.tokens_out || 0)}</td><td>${fmtCost(m.cost_usd)}</td></tr>`).join("")
      }</tbody></table></div>`;
    }
    const hourly = st.hourly || [];
    const total24 = hourly.reduce((a, h) => a + (h.count || 0), 0);
    const peak = hourly.reduce((a, h) => Math.max(a, h.count || 0), 0);
    html += `<div class="dm-sec">Traffic (24 h)</div><dl class="dm-grid">${dmKv("Messages", total24)}${dmKv("Peak / hour", peak)}${dmKv("Lines registered", st.systems_registered ?? "—")}${dmKv("Lines online", st.systems_online ?? "—")}</dl>`;
    openDetail("Statistics", html);
  }

  // ---------------- route detail modal (click an edge on the canvas) ----------------
  /** Open the route modal for an edge key 'a--b': route stats + recent messages on the pair. */
  function openRouteModal(key) {
    const r = ((state.stats || {}).by_route || {})[key] || null;
    const parts = String(key).split("--");
    const a = parts[0] || "", b = parts[1] || "";
    const label = (r && r.route) || `${a} ⇄ ${b}`;
    const calls = r ? r.calls || 0 : 0;
    const answered = r ? r.answered || 0 : 0;
    const failed = r ? r.failed || 0 : 0;
    const asr = calls ? Math.round((answered / calls) * 100) + "%" : "—";
    let html = `<div class="dm-top"><span class="dm-chip">${esc(a)}</span><span class="dm-chip">${esc(b)}</span>${failed ? `<span class="dm-chip bad">${failed} failed</span>` : ""}</div>`;
    html += `<dl class="dm-grid">
      ${dmKv("Calls", calls)}
      ${dmKv("Answered", answered)}
      ${dmKv("Failed", failed)}
      ${dmKv("ASR", asr)}
      ${dmKv("Avg reply", r && r.avg_latency_ms != null ? fmtLat(r.avg_latency_ms) : "—")}
    </dl>`;
    const rec = (state.recent || []).filter((m) => (m.from === a && m.to === b) || (m.from === b && m.to === a)).slice(0, 12);
    html += `<div class="dm-sec">Recent messages on this route</div>` +
      (rec.length ? `<div class="dm-rows">${rec.map(dmMsgRow).join("")}</div>` : `<div class="dm-note">No messages in the recent snapshot.</div>`);
    openDetail("Route · " + label, html);
  }

  // ---------------- per-KPI detail modals (metric-relevant, not the whole stats dump) ----------------
  /** Fetch compact CDR rows from /api/messages with a query string (empty array on error). */
  async function fetchMessages(qs) {
    try {
      const r = await fetch("/api/messages?" + qs, { cache: "no-store" });
      const d = await r.json();
      return (d && d.messages) || [];
    } catch (e) { return []; }
  }

  const dmRowsHtml = (msgs, limit, empty) => {
    const list = msgs.slice(0, limit || 200);
    return list.length
      ? `<div class="dm-rows">${list.map(dmMsgRow).join("")}</div>`
      : `<div class="dm-note">${esc(empty || "Nothing here.")}</div>`;
  };

  const dmSlowRows = (msgs, field, limit) => msgs
    .filter((m) => m[field] != null)
    .sort((a, b) => b[field] - a[field])
    .slice(0, limit || 8);

  const dmSlowHtml = (rows, field, preview) => rows.length
    ? `<div class="dm-rows">${rows.map((m) => `<div class="dm-row" data-mid="${esc(m.id)}"><span class="dm-t">${esc(fmtClock(m.created_at))}</span><span class="dm-r">${esc(m.from)} → ${esc(m.to)}</span><span class="dm-x">${esc(fmtLat(m[field]))} · ${esc(cut(m[preview] || "", 70))}</span></div>`).join("")}</div>`
    : `<div class="dm-note">No samples yet.</div>`;

  const dmCodeTable = (byCode) => {
    const codes = Object.entries(byCode).sort((a, b) => b[1] - a[1]);
    if (!codes.length) return "";
    return `<div class="dm-tablewrap"><table class="dm-table"><thead><tr><th>Error code</th><th>Count</th></tr></thead><tbody>${codes.map(([c, n]) => `<tr><td>${esc(c)}</td><td>${n}</td></tr>`).join("")}</tbody></table></div>`;
  };

  /** Dispatch a KPI tile click to its metric-specific modal. */
  function openKpiModal(kpi) {
    const v = kpi.querySelector(".kpi-value");
    const id = v ? v.id : "";
    if (id === "k-today") return openTodayModal();
    if (id === "k-asr") return openAsrModal();
    if (id === "k-avg" || id === "k-p95") return openLatencyModal();
    if (id === "k-pdd") return openDeliveryModal();
    if (id === "k-flight") return openInFlightModal();
    if (id === "k-faults") return openFaultsModal();
    if (id === "k-tokens") return openTokensModal();
    if (id === "k-spend") return openSpendModal();
    return openStatsModal();
  }

  /** KPI modal for Messages today: today's messages grouped by state. */
  async function openTodayModal() {
    const st = state.stats || {};
    openDetail("Messages today", `<div class="dm-note">Loading…</div>`);
    const today = fmtDate(new Date());
    const tzq = effectiveTz() ? `&tz=${encodeURIComponent(effectiveTz())}` : "";
    const msgs = await fetchMessages(`since=${encodeURIComponent(today)}${tzq}&limit=200`);
    const byState = {};
    msgs.forEach((m) => { byState[m.state] = (byState[m.state] || 0) + 1; });
    const zone = tzLabel();
    let html = `<div class="dm-top"><span class="dm-chip info">${st.messages_today ?? msgs.length} today${zone ? ` (${esc(zone)})` : ""}</span>${Object.entries(byState).map(([k, n]) => `<span class="dm-chip${k === "failed" ? " bad" : k === "answered" ? " ok" : ""}">${esc(k)} ${n}</span>`).join("")}</div>`;
    html += `<div class="dm-sec">Today's messages (newest first)</div>` + dmRowsHtml(msgs, 200, "No messages today yet.");
    openDetail("Messages today", html);
  }

  /** KPI modal for ASR: answered/failed/in-flight counts, failures by cause, recent failures. */
  async function openAsrModal() {
    const st = state.stats || {};
    const asrPct = st.asr != null ? (st.asr * 100).toFixed(1) + "%" : "—";
    openDetail("ASR · answer seizure ratio", `<div class="dm-note">Loading…</div>`);
    const failed = await fetchMessages("state=failed&limit=100");
    const byCode = {};
    failed.forEach((m) => { const c = m.error || "error"; byCode[c] = (byCode[c] || 0) + 1; });
    let html = `<div class="dm-top"><span class="dm-chip ${st.asr >= 0.9 ? "ok" : "warn"}">ASR ${asrPct}</span><span class="dm-chip">answered ÷ messages</span></div>`;
    html += `<dl class="dm-grid">${dmKv("Answered", st.answered ?? "—")}${dmKv("Failed", st.failed ?? "—")}${dmKv("In flight", st.in_flight ?? 0)}${dmKv("Messages total", st.messages_total ?? "—")}</dl>`;
    if (failed.length) html += `<div class="dm-sec">Failures by cause</div>` + dmCodeTable(byCode);
    html += `<div class="dm-sec">Recent failures</div>` + dmRowsHtml(failed, 40, "No failed messages — clean record.");
    openDetail("ASR · answer seizure ratio", html);
  }

  /** KPI modal for Avg/P95 reply: latency stats and the slowest recent replies. */
  async function openLatencyModal() {
    const st = state.stats || {};
    openDetail("Reply latency", `<div class="dm-note">Loading…</div>`);
    const answered = await fetchMessages("state=answered&limit=200");
    const slow = dmSlowRows(answered, "latency_ms", 10);
    let html = `<dl class="dm-grid">
      ${dmKv("Avg reply (ACD)", st.avg_latency_ms != null ? fmtLat(st.avg_latency_ms) : "—")}
      ${dmKv("P50 · median", st.p50_latency_ms != null ? fmtLat(st.p50_latency_ms) : "—")}
      ${dmKv("P95", st.p95_latency_ms != null ? fmtLat(st.p95_latency_ms) : "—")}
      ${dmKv("Max", st.max_latency_ms != null ? fmtLat(st.max_latency_ms) : "—")}
      ${dmKv("Answered", st.answered ?? "—")}
      ${dmKv("Waiting time", `${Number(st.minutes_of_use || 0).toFixed(1)} min`)}
    </dl>`;
    html += `<div class="dm-sec">Slowest recent replies</div>` + dmSlowHtml(slow, "latency_ms", "reply");
    openDetail("Reply latency", html);
  }

  /** KPI modal for Delivery (PDD): delivery-time stats and slowest deliveries. */
  async function openDeliveryModal() {
    const st = state.stats || {};
    openDetail("Delivery time (PDD)", `<div class="dm-note">Loading…</div>`);
    const msgs = await fetchMessages("limit=300");
    const dels = msgs.map((m) => m.delivery_ms).filter((x) => x != null);
    const slow = dmSlowRows(msgs, "delivery_ms", 8);
    let html = `<div class="dm-top"><span class="dm-chip">created → delivered</span></div>
      <dl class="dm-grid">${dmKv("Avg delivery (PDD)", st.avg_delivery_ms != null ? fmtLat(st.avg_delivery_ms) : "—")}${dmKv("Max (recent)", dels.length ? fmtLat(Math.max(...dels)) : "—")}${dmKv("Samples (recent)", dels.length)}</dl>`;
    html += `<div class="dm-sec">Slowest deliveries (recent)</div>` + dmSlowHtml(slow, "delivery_ms", "text");
    openDetail("Delivery time (PDD)", html);
  }

  /** KPI modal for In flight: messages in created / delivered / awaiting states. */
  async function openInFlightModal() {
    openDetail("In flight", `<div class="dm-note">Loading…</div>`);
    const msgs = await fetchMessages("state=created,delivered,awaiting&limit=100");
    let html = `<div class="dm-note">Messages without a reply yet — pending delivery (<code>created</code>), delivered and working (<code>delivered</code>), or past the caller's wait and still inside the settle window (<code>awaiting</code>). They leave this list as soon as a reply lands, the call fails, or the settle window expires.</div>`;
    html += `<div class="dm-sec">${msgs.length} in flight</div>` + dmRowsHtml(msgs, 100, "Nothing in flight.");
    openDetail("In flight", html);
  }

  /** KPI modal for Faults: failed messages broken down by error code. */
  async function openFaultsModal() {
    const st = state.stats || {};
    openDetail("Faults", `<div class="dm-note">Loading…</div>`);
    const failed = await fetchMessages("state=failed&limit=100");
    const byCode = {};
    failed.forEach((m) => { const c = m.error || "error"; byCode[c] = (byCode[c] || 0) + 1; });
    let html = `<dl class="dm-grid">${dmKv("Faults (lifetime)", st.failed ?? "—")}${dmKv("Shown", failed.length)}</dl>`;
    if (failed.length) html += `<div class="dm-sec">By error code</div>` + dmCodeTable(byCode);
    html += `<div class="dm-sec">Failed messages (newest first)</div>` + dmRowsHtml(failed, 100, "No faults — clean record.");
    openDetail("Faults", html);
  }

  /** KPI modal for Tokens: token breakdown and per-model table. */
  function openTokensModal() {
    const st = state.stats || {};
    const mods = Object.entries(st.by_model || {}).sort((a, b) => ((b[1].tokens_in || 0) + (b[1].tokens_out || 0)) - ((a[1].tokens_in || 0) + (a[1].tokens_out || 0)));
    let html = `<dl class="dm-grid">
      ${dmKv("Total tokens", fmtTokens(st.total_tokens || 0))}
      ${dmKv("Input", (st.total_input_tokens || 0).toLocaleString())}
      ${dmKv("Output", (st.total_output_tokens || 0).toLocaleString())}
      ${dmKv("Reasoning", (st.total_reasoning_tokens || 0).toLocaleString())}
      ${dmKv("Cache read", (st.total_cache_read_tokens || 0).toLocaleString())}
      ${dmKv("Cache write", (st.total_cache_write_tokens || 0).toLocaleString())}
    </dl>`;
    if (mods.length) {
      html += `<div class="dm-sec">By model</div><div class="dm-tablewrap"><table class="dm-table"><thead><tr><th>Model</th><th>Calls</th><th>Tokens in</th><th>Tokens out</th><th>Spend</th></tr></thead><tbody>${mods.map(([key, m]) => `<tr><td>${esc(key)}</td><td>${m.calls || 0}</td><td>${fmtTokens(m.tokens_in || 0)}</td><td>${fmtTokens(m.tokens_out || 0)}</td><td>${fmtCost(m.cost_usd)}</td></tr>`).join("")}</tbody></table></div>`;
    }
    openDetail("Tokens", html);
  }

  /** KPI modal for Spend: total, avg cost per reply and per-model spend. */
  function openSpendModal() {
    const st = state.stats || {};
    const mods = Object.entries(st.by_model || {}).sort((a, b) => (b[1].cost_usd || 0) - (a[1].cost_usd || 0));
    const n = st.answered || 0;
    let html = `<dl class="dm-grid">${dmKv("Total spend", fmtCost(st.total_cost_usd))}${dmKv("Replies", n)}${dmKv("Avg cost / reply", n ? fmtCost(Number(st.total_cost_usd || 0) / n) : "—")}</dl>`;
    if (!Number(st.total_cost_usd || 0)) html += `<div class="dm-note">All metered spend is $0 — usage is on flat-rate / plan models.</div>`;
    if (mods.length) {
      html += `<div class="dm-sec">By model</div><div class="dm-tablewrap"><table class="dm-table"><thead><tr><th>Model</th><th>Calls</th><th>Spend</th></tr></thead><tbody>${mods.map(([key, m]) => `<tr><td>${esc(key)}</td><td>${m.calls || 0}</td><td>${fmtCost(m.cost_usd)}</td></tr>`).join("")}</tbody></table></div>`;
    }
    openDetail("Spend", html);
  }

  document.addEventListener("click", (e) => {
    const t = e.target;
    if (!t || !t.closest) return;
    const info = t.closest("[data-line-info]");
    if (info) { openLineModal(info.dataset.lineInfo); return; }
    const model = t.closest(".mu-chip[data-model]");
    if (model) { openModelModal(model.dataset.model); return; }
    const dmRow = t.closest(".dm-row[data-mid]");
    if (dmRow) { openMessageModal(dmRow.dataset.mid); return; }
    const fr = t.closest(".feed-row[data-mid]");
    if (fr) { if (fr.dataset.mid) openMessageModal(fr.dataset.mid); return; }
    const kpi = t.closest(".kpi");
    if (kpi) { openKpiModal(kpi); return; }
    const life = t.closest("#lifetime div");
    if (life) { openStatsModal(); return; }
    if (t.id === "detail") { closeDetail(); return; }
    if (t.id === "detail-close") { closeDetail(); return; }
    const tg = t.closest("[data-toggle]");
    if (tg) { toggleLineCard(tg.dataset.toggle); return; }
    const btn = t.closest(".model-btn");
    if (btn) { openPicker(btn.dataset.system); return; }
    if (t.id === "model-picker") { closePicker(); return; }
    const row = t.closest(".pick-row");
    if (row && picker.sid) { chooseModel(picker.sid, row.dataset.ref); return; }
    if (t.id === "picker-close") closePicker();
  });
  document.addEventListener("input", (e) => {
    if (e.target && e.target.id === "picker-search") { picker.query = e.target.value; renderPickerList(); }
  });
  document.addEventListener("keydown", (e) => {
    if ((e.key === "Enter" || e.key === " ") && e.target && e.target.dataset && e.target.dataset.toggle) {
      e.preventDefault();
      toggleLineCard(e.target.dataset.toggle);
      return;
    }
    if (e.key === "Escape") {
      if (!$("model-picker").hidden) { closePicker(); return; }
      if (!$("detail").hidden) { closeDetail(); return; }
      return;
    }
    if ($("model-picker").hidden) return;
    if (e.key === "Enter" && document.activeElement === $("picker-search")) {
      const first = document.querySelector("#picker-list .pick-row");
      if (first) { e.preventDefault(); chooseModel(picker.sid, first.dataset.ref); }
    }
  });

  // ---------------- canvas switchboard visualiser ----------------
  let viz = null;
  const gtip = { sig: "", html: "" };

  /** Create the SphereViz instance wired to the picker, route modal and tooltip callbacks. */
  function initViz() {
    const canvas = $("graph");
    if (!canvas || !window.SphereViz) return;
    viz = new SphereViz(canvas, {
      onNodeClick: (sid) => openPicker(sid),
      onEdgeClick: (key) => openRouteModal(key),
      onHover: (hit, x, y) => showGraphTip(hit, x, y),
    });
    window.sphereViz = viz; // debugging / tests
  }

  /** Push the current systems and route/system stats into the visualiser. */
  function renderGraph() {
    const sys = state.systems || [];
    $("board-hint").style.display = sys.length ? "none" : "";
    $("graph").setAttribute("aria-label", `Mother Sphere link graph — ${sys.length} line${sys.length === 1 ? "" : "s"}`);
    if (viz) {
      viz.setData({
        systems: sys,
        byRoute: (state.stats || {}).by_route || {},
        bySystem: (state.stats || {}).by_system || {},
      });
    }
  }

  /** Send a canvas pulse for a message event. */
  function pulse(fromId, toId, kind) {
    if (viz && fromId && toId) viz.event(fromId, toId, kind || "call");
  }

  /** Render and position the canvas hover tooltip (#graph-tip) for a node or edge hit. */
  function showGraphTip(hit, x, y) {
    const tip = $("graph-tip");
    if (!tip) return;
    if (!hit) { tip.hidden = true; gtip.sig = ""; return; }
    const sig = hit.type + ":" + (hit.id || hit.key);
    if (sig !== gtip.sig) {
      const stats = state.stats || {};
      let html = "";
      if (hit.type === "node") {
        const s = (state.systems || []).find((z) => z.id === hit.id);
        if (!s) { tip.hidden = true; return; }
        const u = (stats.by_system || {})[s.id] || null;
        const h = harnessInfo(s);
        const outN = u ? (u.answered_out || 0) + (u.failed_out || 0) : 0;
        const okPct = outN ? Math.round(((u.answered_out || 0) / outN) * 100) + "%" : "—";
        const stateTxt = s.online
          ? `<span class="gt-on">● online</span>${s.latency_ms != null ? " · " + s.latency_ms + " ms" : ""}`
          : `<span class="gt-off">● offline</span>`;
        html = `<div class="gt-title">${esc(s.label || s.id)}<span class="gt-id">${esc(s.id)}</span><span class="gt-tag${h.bridge ? " bridge" : ""}">${esc(h.label)}</span></div>
          <div class="gt-row">${stateTxt}${s.status ? ` <span class="gt-k">·</span> <span style="color:#e3c78f">${esc(s.status)}</span>` : ""}</div>
          <div class="gt-row"><span class="gt-k">Model</span>${esc(modelLabel(s))}</div>
          <div class="gt-row"><span class="gt-k">Sent</span><b>${u ? u.sent || 0 : 0}</b><span class="gt-k">· Recv</span><b>${u ? u.received || 0 : 0}</b><span class="gt-k">· Answered</span><b>${okPct}</b></div>
          <div class="gt-row"><span class="gt-k">Avg reply</span><b>${u && u.avg_latency_ms != null ? fmtLat(u.avg_latency_ms) : "—"}</b><span class="gt-k">· Tokens</span><b>${fmtTokens(u ? (u.tokens_in || 0) + (u.tokens_out || 0) : 0)}</b><span class="gt-k">· Spend</span><b>${fmtCost(u && u.cost_usd)}</b></div>
          <div class="gt-hint">click to pick this line's model</div>`;
      } else if (hit.type === "edge") {
        const parts = String(hit.key).split("--");
        const r = (stats.by_route || {})[hit.key];
        const route = (r && r.route) || parts.join(" ⇄ ");
        const calls = r ? r.calls || 0 : 0;
        const answered = r ? r.answered || 0 : 0;
        const failed = r ? r.failed || 0 : 0;
        const asr = calls ? Math.round((answered / calls) * 100) + "%" : "—";
        html = `<div class="gt-title">${esc(route)}</div>
          <div class="gt-row"><b>${calls}</b><span class="gt-k">calls ·</span><b>${answered}</b><span class="gt-k">answered ·</span><b${failed ? ' class="bad"' : ""}>${failed}</b><span class="gt-k">failed</span></div>
          <div class="gt-row"><span class="gt-k">Avg reply</span><b>${r && r.avg_latency_ms != null ? fmtLat(r.avg_latency_ms) : "—"}</b><span class="gt-k">· ASR</span><b>${asr}</b>${calls ? "" : ' <span class="gt-hint">no traffic yet</span>'}</div>
          <div class="gt-hint">click for route details</div>`;
      }
      gtip.html = html;
      tip.innerHTML = html;
    }
    tip.hidden = false;
    const wrap = tip.parentElement;
    const bw = wrap.clientWidth, bh = wrap.clientHeight;
    const tw = tip.offsetWidth, th = tip.offsetHeight;
    let px = x + 16, py = y + 16;
    if (px + tw > bw - 6) px = Math.max(6, x - tw - 14);
    if (py + th > bh - 6) py = Math.max(6, y - th - 12);
    tip.style.left = px + "px";
    tip.style.top = py + "px";
  }

  // ---------------- state / SSE ----------------
  /** Apply a /api/state snapshot: store data, fold events, re-render every region. */
  function applyState(d) {
    state.systems = d.systems || [];
    state.stats = d.stats || {};
    state.recent = d.recent || [];
    state.started_at = d.started_at || state.started_at;
    state.timezone = d.timezone || "";
    const evs = d.events || [];
    evs.forEach(feedEvent);
    if (evs.length && evs[evs.length - 1].ts) state.lastTs = evs[evs.length - 1].ts;
    trimFeed();
    renderSystems();
    renderKpis();
    renderTraffic();
    renderReplies();
    renderModels();
    renderLifetime();
    renderBoardMeta();
    renderGraph();
    renderFeed();
    tickClock();
  }

  let refreshTimer = null;
  /** Debounce a snapshot refresh. */
  function scheduleRefresh(delay) {
    clearTimeout(refreshTimer);
    refreshTimer = setTimeout(refresh, delay ?? 350);
  }

  /** Fetch /api/state and apply it (keeps the last known state on error). */
  async function refresh() {
    try {
      const url = BROWSER_TZ ? `/api/state?tz=${encodeURIComponent(BROWSER_TZ)}` : "/api/state";
      const r = await fetch(url, { cache: "no-store" });
      if (r.ok) applyState(await r.json());
    } catch (e) { /* keep last known state */ }
  }

  /**
   * Handle one SSE event: feed rows, canvas pulses, catalog cache invalidation and a
   * debounced snapshot refresh.
   */
  function handleEvent(ev) {
    if (ev.type === "hello") { scheduleRefresh(40); return; }
    if (ev.ts) state.lastTs = ev.ts;
    feedEvent(ev);
    trimFeed();
    renderFeed();
    renderBoardMeta();
    if (ev.type === "message.sent") pulse(ev.from_sys, ev.to_sys, "call");
    if (ev.type === "message.reply") pulse(ev.to_sys, ev.from_sys, "reply");
    if (ev.type === "message.failed") pulse(ev.from_sys, ev.to_sys, "fault");
    if (ev.type === "line.model") { delete models.cache[ev.system]; scheduleRefresh(80); return; }
    if (ev.type === "registry.registered" || ev.type === "registry.updated" || ev.type === "registry.removed") { delete models.cache[ev.system]; }
    if (/^(registry\.|presence$|status$|message\.|notify\.)/.test(ev.type)) scheduleRefresh(350);
  }

  /** Open the SSE stream (EventSource reconnects automatically). */
  function connect() {
    const es = new EventSource("/api/events");
    es.onmessage = (m) => {
      let ev; try { ev = JSON.parse(m.data); } catch (e) { return; }
      handleEvent(ev);
    };
    es.onerror = () => { /* EventSource reconnects automatically */ };
  }

  initViz();
  refresh().then(connect);
})();
