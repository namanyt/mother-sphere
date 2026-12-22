/* SphereViz — responsive canvas switchboard visualiser for Mother Sphere.
 *
 * Draws lines (nodes) on an elliptical ring with pulsing halos and rotating tick rings, all-pairs
 * links as bowed bezier edges (thickness + flowing dashes scale with traffic), travelled comet
 * packets for live call/reply/fault events, expanding arrival ripples, hover hit-testing and
 * click callbacks. Everything scales with the container: geometry is derived from the canvas's
 * real width & height and a unit factor s (node size, fonts, strokes, badges, packets) so the
 * mesh fills a 2250-px desktop viewport as naturally as a 700-px narrow one.
 */
(() => {
  "use strict";
  const TAU = Math.PI * 2;
  const FONT = '"Inter", "Segoe UI Variable", "Segoe UI", system-ui, -apple-system, Roboto, "Helvetica Neue", Arial, sans-serif';
  const clamp = (v, a, b) => Math.max(a, Math.min(b, v));

  function harnessName(h) {
    h = String(h || "opencode");
    return h.startsWith("bridge:") ? h.slice(7) : h;
  }
  function isBridge(h) {
    return String(h || "").startsWith("bridge");
  }
  function rrect(ctx, x, y, w, h, r) {
    ctx.beginPath();
    if (ctx.roundRect) { ctx.roundRect(x, y, w, h, r); return; }
    ctx.moveTo(x + r, y);
    ctx.arcTo(x + w, y, x + w, y + h, r);
    ctx.arcTo(x + w, y + h, x, y + h, r);
    ctx.arcTo(x, y + h, x, y, r);
    ctx.arcTo(x, y, x + w, y, r);
    ctx.closePath();
  }

  class SphereViz {
    constructor(canvas, opts = {}) {
      this.canvas = canvas;
      this.ctx = canvas.getContext("2d");
      this.wrap = canvas.parentElement;
      this.opts = opts;
      this.dpr = 1; this.W = 0; this.H = 0;
      this.systems = [];
      this.byRoute = {};
      this.bySystem = {};
      this.nodes = new Map();
      this.edges = [];
      this.s = 1;
      this.geo = { cx: 0, cy: 0, rx: 0, ey: 0, R: 24, s: 1 };
      this.packets = [];
      this.ripples = [];
      this.hover = null;
      this._hoverSig = "";
      this.t0 = performance.now();
      this.reduced = !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
      this.running = false;
      this._tick = this._tick.bind(this);
      this._onResize = () => this._resize();
      if (window.ResizeObserver) new ResizeObserver(this._onResize).observe(this.wrap);
      else window.addEventListener("resize", this._onResize);
      canvas.addEventListener("mousemove", (e) => this._mouse(e));
      canvas.addEventListener("mouseleave", () => this._leave());
      canvas.addEventListener("click", (e) => this._click(e));
      document.addEventListener("visibilitychange", () => {
        if (!document.hidden) this._loop();
      });
      this._resize();
      this._loop();
    }

    // -- public API ------------------------------------------------------------
    setData({ systems, byRoute, bySystem } = {}) {
      this.systems = Array.isArray(systems) ? systems.slice() : [];
      this.byRoute = byRoute || {};
      this.bySystem = bySystem || {};
      this._layout();
      if (this.reduced) this.draw();
    }

    event(fromId, toId, kind = "call") {
      if (this.reduced) return;
      if (!fromId || !toId || !this.nodes.has(fromId) || !this.nodes.has(toId)) return;
      const key = fromId < toId ? `${fromId}--${toId}` : `${toId}--${fromId}`;
      const e = this.edges.find((x) => x.key === key);
      if (!e) return;
      this.packets.push({
        from: fromId, to: toId, ctrl: e.ctrl, t0: performance.now(),
        dur: kind === "reply" ? 820 : kind === "fault" ? 480 : 780, kind,
      });
    }

    // -- layout ------------------------------------------------------------------
    _resize() {
      const rect = this.wrap.getBoundingClientRect();
      const w = Math.max(140, Math.round(rect.width));
      const h = Math.max(140, Math.round(rect.height));
      this.dpr = Math.min(2.5, window.devicePixelRatio || 1);
      if (w === this.W && h === this.H && this.canvas.width === Math.round(w * this.dpr)) return;
      this.W = w; this.H = h;
      this.canvas.width = Math.round(w * this.dpr);
      this.canvas.height = Math.round(h * this.dpr);
      this.canvas.style.width = w + "px";
      this.canvas.style.height = h + "px";
      this._layout();
      this.draw();
    }

    _layout() {
      const sys = this.systems, W = this.W, H = this.H, n = sys.length;
      // unit scale: everything visual scales with the canvas (grows on big displays, gently
      // shrinks on short/narrow ones)
      const s = clamp(Math.min(W / 560, H / 350), 0.78, 2.1);
      const R = 24 * s;
      const cx = W / 2;
      const sidePad = Math.max(R + 24 * s, 90 * s);
      let rx = 0, ey = 0, cy = H / 2;
      if (n >= 3) {
        const topPad = R + 10 * s;
        const bottomPad = R + 46 * s;
        ey = Math.max(24 * s, (H - topPad - bottomPad) / 2);
        cy = topPad + ey;
        rx = Math.max(60 * s, Math.min(W / 2 - sidePad, ey * 2.35));
      } else if (n === 2) {
        rx = Math.max(60 * s, Math.min(W * 0.26, 190 * s));
      }
      this.s = s;
      this.geo = { cx, cy, rx, ey, R, s };
      const nodes = new Map();
      sys.forEach((st, i) => {
        let x, y;
        if (n === 1) { x = cx; y = cy; }
        else if (n === 2) { x = cx + (i === 0 ? -1 : 1) * rx; y = cy; }
        else {
          const a = -Math.PI / 2 + (i * TAU) / n;
          x = cx + Math.cos(a) * rx;
          y = cy + Math.sin(a) * ey;
        }
        const u = this.bySystem[st.id] || null;
        nodes.set(st.id, {
          // compact, unique id on the canvas (full label lives in the hover tooltip / cards)
          id: st.id, label: st.id,
          harness: harnessName(st.harness), bridge: isBridge(st.harness),
          online: !!st.online, latency: st.latency_ms,
          x, y, r: R, idx: i,
          sent: u ? u.sent || 0 : 0,
          recv: u ? u.received || 0 : 0,
        });
      });
      this.nodes = nodes;
      const edges = [];
      const ids = [...nodes.keys()].sort();
      for (let i = 0; i < ids.length; i++) {
        for (let j = i + 1; j < ids.length; j++) {
          const a = ids[i], b = ids[j];
          const na = nodes.get(a), nb = nodes.get(b);
          const key = `${a}--${b}`;
          const rt = this.byRoute[key] || null;
          const mx = (na.x + nb.x) / 2, my = (na.y + nb.y) / 2;
          const dx = nb.x - na.x, dy = nb.y - na.y;
          const len = Math.hypot(dx, dy) || 1;
          const nx = -dy / len, ny = dx / len;
          // bow the curve away from the centre; chords through the centre pick a stable side
          let side = nx * (mx - cx) + ny * (my - cy) * 1.2;
          if (Math.abs(side) < 1) side = (na.idx + nb.idx) % 2 === 0 ? 1 : -1;
          const bend = Math.min(58 * s, 18 * s + len * 0.09) * (side >= 0 ? 1 : -1);
          edges.push({
            a, b, key, na, nb,
            ctrl: { x: mx + nx * bend, y: my + ny * bend },
            calls: rt ? rt.calls || 0 : 0,
            answered: rt ? rt.answered || 0 : 0,
            failed: rt ? rt.failed || 0 : 0,
            avg: rt ? rt.avg_latency_ms : null,
            route: rt && rt.route ? rt.route : `${a} ⇄ ${b}`,
          });
        }
      }
      this.edges = edges;
    }

    _q(a, c, b, t) {
      const u = 1 - t;
      return {
        x: u * u * a.x + 2 * u * t * c.x + t * t * b.x,
        y: u * u * a.y + 2 * u * t * c.y + t * t * b.y,
      };
    }

    // -- loop --------------------------------------------------------------------
    _loop() {
      if (this.running || this.reduced || document.hidden) { this.draw(); return; }
      this.running = true;
      requestAnimationFrame(this._tick);
    }
    _tick() {
      this.running = false;
      if (document.hidden) return;
      this.draw();
      this.running = true;
      requestAnimationFrame(this._tick);
    }

    // -- drawing -------------------------------------------------------------------
    draw() {
      const ctx = this.ctx;
      if (!ctx || !this.W || !this.H) return;
      const now = performance.now();
      const t = this.reduced ? 0 : (now - this.t0) / 1000;
      ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
      ctx.clearRect(0, 0, this.W, this.H);
      if (!this.nodes.size) return;
      const { cx, cy, rx, ey, s } = this.geo;
      const rr = rx || 150 * s;
      const ee = ey || 84 * s;
      this._drawDecor(ctx, t, cx, cy, rr, ee, s);
      this._drawEdges(ctx, t, s);
      this._drawPackets(ctx, now, s);
      this.nodes.forEach((node) => this._drawNode(ctx, node, t, s));
      this._drawRipples(ctx, now, s);
    }

    _drawDecor(ctx, t, cx, cy, rx, ey, s) {
      ctx.save();
      ctx.translate(cx, cy);
      for (const [k, dash, alpha] of [[0.6, null, 0.09], [1.0, [3, 9], 0.13], [1.15, null, 0.08]]) {
        ctx.beginPath();
        ctx.ellipse(0, 0, rx * k, ey * k, 0, 0, TAU);
        ctx.strokeStyle = `rgba(76,195,255,${alpha})`;
        ctx.lineWidth = Math.max(1, 1 * s);
        if (dash) { ctx.setLineDash([dash[0] * s, dash[1] * s]); ctx.lineDashOffset = -t * 5 * s; } else ctx.setLineDash([]);
        ctx.stroke();
      }
      ctx.setLineDash([]);
      ctx.strokeStyle = "rgba(76,195,255,0.05)";
      ctx.lineWidth = Math.max(1, 1 * s);
      ctx.beginPath();
      ctx.moveTo(-rx * 1.24, 0); ctx.lineTo(rx * 1.24, 0);
      ctx.moveTo(0, -ey * 1.24); ctx.lineTo(0, ey * 1.24);
      ctx.stroke();
      // slow rotating sweep arc on the outer ring
      const a0 = (t * 0.32) % TAU;
      const x0 = Math.cos(a0) * rx * 1.15, y0 = Math.sin(a0) * ey * 1.15;
      const x1 = Math.cos(a0 + 1.05) * rx * 1.15, y1 = Math.sin(a0 + 1.05) * ey * 1.15;
      const grad = ctx.createLinearGradient(x0, y0, x1, y1);
      grad.addColorStop(0, "rgba(76,195,255,0)");
      grad.addColorStop(1, "rgba(76,195,255,0.42)");
      ctx.beginPath();
      ctx.ellipse(0, 0, rx * 1.15, ey * 1.15, 0, a0, a0 + 1.05);
      ctx.strokeStyle = grad;
      ctx.lineWidth = 1.6 * s;
      ctx.stroke();
      ctx.restore();
    }

    _clearance(p, s) {
      let best = 999 * s;
      for (const n of this.nodes.values()) {
        best = Math.min(best, Math.hypot(p.x - n.x, p.y - n.y) - n.r - 20 * s);
        const dx = Math.max(0, Math.abs(p.x - n.x) - 70 * s);
        const dy = Math.max(0, Math.max((n.y + n.r + 6 * s) - p.y, p.y - (n.y + n.r + 42 * s)));
        best = Math.min(best, Math.hypot(dx, dy));
      }
      return best;
    }

    _labelPoint(e, s) {
      for (const t of [0.5, 0.42, 0.58, 0.34, 0.66, 0.26, 0.74, 0.2, 0.8]) {
        const p = this._q(e.na, e.ctrl, e.nb, t);
        if (this._clearance(p, s) >= 14 * s) return p;
      }
      let best = null, bestC = -1e9;
      for (const t of [0.5, 0.35, 0.65, 0.25, 0.75]) {
        const p = this._q(e.na, e.ctrl, e.nb, t);
        const c = this._clearance(p, s);
        if (c > bestC) { bestC = c; best = p; }
      }
      return best;
    }

    _drawEdges(ctx, t, s) {
      const hv = this.hover;
      const n = this.nodes.size;
      // dense meshes: only the busiest few edges carry a visible badge (hover shows any edge's badge)
      const ranked = this.edges.filter((e) => e.calls > 0).sort((a, b) => b.calls - a.calls);
      const maxBadges = n <= 4 ? ranked.length : n <= 6 ? 5 : 4;
      const badgeKeys = new Set(ranked.slice(0, maxBadges).map((e) => e.key));
      for (const e of this.edges) {
        const active = e.calls > 0;
        const hot = (hv && hv.type === "edge" && hv.key === e.key) ||
          (hv && hv.type === "node" && (hv.id === e.a || hv.id === e.b));
        const dim = !!hv && !hot;
        // volume-weighted hierarchy: busy links glow and flow faster, quiet ones stay whisper-thin
        const vol = clamp(Math.log2(1 + e.calls) / 5, 0, 1);
        const w = (active ? clamp(1 + Math.log2(1 + e.calls) * 0.55, 1, 4.2) : 1) * s;
        const alpha = (active ? 0.10 + 0.26 * vol : 0.08) * (dim ? 0.35 : 1);
        ctx.save();
        ctx.beginPath();
        ctx.moveTo(e.na.x, e.na.y);
        ctx.quadraticCurveTo(e.ctrl.x, e.ctrl.y, e.nb.x, e.nb.y);
        ctx.strokeStyle = `rgba(76,195,255,${alpha})`;
        ctx.lineWidth = w + (hot ? 1.2 * s : 0);
        ctx.stroke();
        if (active) {
          // ambient traffic flow — moving dashes, faster + brighter on busier routes
          ctx.beginPath();
          ctx.moveTo(e.na.x, e.na.y);
          ctx.quadraticCurveTo(e.ctrl.x, e.ctrl.y, e.nb.x, e.nb.y);
          ctx.setLineDash([2 * s, 12 * s]);
          ctx.lineDashOffset = -t * clamp(14 + e.calls * 1.3, 14, 48) * s;
          ctx.strokeStyle = `rgba(150,222,255,${(0.07 + 0.23 * vol) * (dim ? 0.3 : 1)})`;
          ctx.lineWidth = Math.min(2 * s, w);
          ctx.stroke();
          ctx.setLineDash([]);
          if (!badgeKeys.has(e.key) && !hot) {
            ctx.restore();
            continue;
          }
          // calls badge — placed on the curve where it clears node discs and label boxes
          const p = this._labelPoint(e, s);
          const txt = `${e.calls} call${e.calls === 1 ? "" : "s"}`;
          ctx.font = `600 ${10 * s}px ` + FONT;
          ctx.textAlign = "center";
          ctx.textBaseline = "middle";
          const tw = ctx.measureText(txt).width;
          ctx.fillStyle = "rgba(9,15,24,0.74)";
          rrect(ctx, p.x - tw / 2 - 5 * s, p.y - 8 * s, tw + 10 * s, 16 * s, 8 * s);
          ctx.fill();
          ctx.fillStyle = dim ? "rgba(150,175,200,0.45)"
            : e.failed ? "rgba(255,150,160,0.92)" : "rgba(166,192,218,0.92)";
          ctx.fillText(txt, p.x, p.y + 0.5 * s);
          if (e.failed && !dim) {
            ctx.beginPath();
            ctx.arc(p.x + tw / 2 + 8.5 * s, p.y, 2.6 * s, 0, TAU);
            ctx.fillStyle = "#ff6f7f";
            ctx.fill();
          }
        }
        ctx.restore();
      }
    }

    _fit(ctx, text, maxW) {
      if (ctx.measureText(text).width <= maxW) return text;
      let lo = 0, hi = text.length;
      while (lo < hi) {
        const mid = (lo + hi + 1) >> 1;
        if (ctx.measureText(text.slice(0, mid) + "…").width <= maxW) lo = mid; else hi = mid - 1;
      }
      return text.slice(0, lo).trimEnd() + "…";
    }

    _drawNode(ctx, node, t, s) {
      const { x, y, r } = node;
      const on = node.online;
      const hv = this.hover;
      const hovered = !!hv && hv.type === "node" && hv.id === node.id;
      const dim = !!hv && !hovered && !(hv.type === "edge" && (hv.a === node.id || hv.b === node.id));
      const phase = node.idx * 1.7;
      ctx.save();
      ctx.globalAlpha = dim ? 0.42 : 1;

      // breathing halo
      const pulse = this.reduced ? 0.5 : 0.5 + 0.5 * Math.sin(t * 1.15 + phase);
      const halo = ctx.createRadialGradient(x, y, r * 0.55, x, y, r + 24 * s);
      if (on) {
        halo.addColorStop(0, `rgba(76,195,255,${0.15 + 0.07 * pulse})`);
        halo.addColorStop(1, "rgba(76,195,255,0)");
      } else {
        halo.addColorStop(0, "rgba(120,140,160,0.09)");
        halo.addColorStop(1, "rgba(120,140,160,0)");
      }
      ctx.fillStyle = halo;
      ctx.beginPath(); ctx.arc(x, y, r + 24 * s, 0, TAU); ctx.fill();

      // rotating tick ring
      ctx.beginPath(); ctx.arc(x, y, r + 7.5 * s, 0, TAU);
      ctx.setLineDash([4.5 * s, 7.5 * s]);
      ctx.lineDashOffset = (node.idx % 2 ? 1 : -1) * t * 8 * s;
      ctx.strokeStyle = on ? "rgba(76,195,255,0.36)" : "rgba(120,140,160,0.22)";
      ctx.lineWidth = 1.2 * s;
      ctx.stroke();
      ctx.setLineDash([]);

      // core disc
      ctx.beginPath(); ctx.arc(x, y, r, 0, TAU);
      const fill = ctx.createRadialGradient(x - r * 0.3, y - r * 0.32, 2, x, y, r);
      fill.addColorStop(0, on ? "#1b3c5a" : "#151f2b");
      fill.addColorStop(1, "#0a1523");
      ctx.fillStyle = fill;
      ctx.fill();
      ctx.lineWidth = (hovered ? 2.4 : 1.7) * s;
      ctx.strokeStyle = on ? "#4cc3ff" : "#3a4c5f";
      if (!on) ctx.setLineDash([4 * s, 4 * s]);
      if (on) { ctx.shadowColor = "rgba(76,195,255,0.55)"; ctx.shadowBlur = (hovered ? 20 : 11) * s; }
      ctx.stroke();
      ctx.shadowBlur = 0;
      ctx.setLineDash([]);

      // core dot
      ctx.beginPath(); ctx.arc(x, y, (hovered ? 6 : 5) * s, 0, TAU);
      ctx.fillStyle = on ? "#9be4ff" : "#46586b";
      ctx.fill();

      // rotating inner arc tick (activity feel)
      if (on && !this.reduced) {
        const a = t * (0.5 + node.idx * 0.07) + phase;
        ctx.beginPath();
        ctx.arc(x, y, r - 5 * s, a, a + 0.7);
        ctx.strokeStyle = "rgba(155,228,255,0.55)";
        ctx.lineWidth = 1.4 * s;
        ctx.stroke();
      }

      // labels
      const maxW = Math.max(64 * s, Math.min(190 * s, 2 * Math.min(x - 8, this.W - x - 8)));
      const sub = on
        ? (node.latency != null ? `${node.latency} ms` : "online")
        : "offline";
      ctx.textAlign = "center";
      ctx.textBaseline = "alphabetic";
      ctx.lineJoin = "round";
      const ly = y + r + 21 * s;
      let fsize = 13.5 * s;
      ctx.font = `600 ${fsize}px ` + FONT;
      let name = node.label;
      const fullW = ctx.measureText(name).width;
      if (fullW > maxW) {
        // step the font down a touch for long labels before resorting to an ellipsis
        const shrunk = Math.max(10.5 * s, fsize * (maxW / fullW));
        if (shrunk >= 11.5 * s) { fsize = shrunk; ctx.font = `600 ${fsize}px ` + FONT; }
        name = this._fit(ctx, name, maxW);
      }
      ctx.lineWidth = 4 * s; ctx.strokeStyle = "rgba(8,13,21,0.92)";
      ctx.strokeText(name, x, ly);
      ctx.fillStyle = on ? "#eef6fc" : "#9fb2c4";
      ctx.fillText(name, x, ly);
      ctx.font = `500 ${11 * s}px ` + FONT;
      const subTxt = this._fit(ctx, sub, maxW);
      ctx.strokeText(subTxt, x, ly + 15 * s);
      ctx.fillStyle = on ? "rgba(139,159,179,0.95)" : "rgba(255,130,140,0.9)";
      ctx.fillText(subTxt, x, ly + 15 * s);
      ctx.restore();
    }

    _drawPackets(ctx, now, s) {
      this.packets = this.packets.filter((p) => {
        const na = this.nodes.get(p.from), nb = this.nodes.get(p.to);
        if (!na || !nb) return false;
        const u = (now - p.t0) / p.dur;
        if (u >= 1) {
          this.ripples.push({ id: p.to, t0: now, kind: p.kind });
          return false;
        }
        const col = p.kind === "reply" ? "85,214,160" : p.kind === "fault" ? "255,111,127" : "110,205,255";
        ctx.save();
        // trailing streak
        for (let k = 6; k >= 1; k--) {
          const u0 = clamp(u - (k - 1) * 0.032, 0, 1), u1 = clamp(u - k * 0.032, 0, 1);
          const q0 = this._q(na, p.ctrl, nb, u0), q1 = this._q(na, p.ctrl, nb, u1);
          ctx.beginPath();
          ctx.moveTo(q0.x, q0.y); ctx.lineTo(q1.x, q1.y);
          ctx.strokeStyle = `rgba(${col},${0.44 * (1 - k / 7)})`;
          ctx.lineWidth = (2.6 - k * 0.28) * s;
          ctx.lineCap = "round";
          ctx.stroke();
        }
        const head = this._q(na, p.ctrl, nb, u);
        const gr = ctx.createRadialGradient(head.x, head.y, 0, head.x, head.y, 15 * s);
        gr.addColorStop(0, `rgba(${col},0.95)`);
        gr.addColorStop(0.35, `rgba(${col},0.38)`);
        gr.addColorStop(1, `rgba(${col},0)`);
        ctx.fillStyle = gr;
        ctx.beginPath(); ctx.arc(head.x, head.y, 15 * s, 0, TAU); ctx.fill();
        ctx.fillStyle = `rgb(${col})`;
        ctx.beginPath(); ctx.arc(head.x, head.y, 3.1 * s, 0, TAU); ctx.fill();
        ctx.restore();
        return true;
      });
    }

    _drawRipples(ctx, now, s) {
      this.ripples = this.ripples.filter((rp) => {
        const node = this.nodes.get(rp.id);
        if (!node) return false;
        const u = (now - rp.t0) / 950;
        if (u >= 1) return false;
        const col = rp.kind === "reply" ? "85,214,160" : rp.kind === "fault" ? "255,111,127" : "76,195,255";
        ctx.save();
        ctx.beginPath();
        ctx.arc(node.x, node.y, node.r + 5 * s + u * 27 * s, 0, TAU);
        ctx.strokeStyle = `rgba(${col},${0.55 * (1 - u)})`;
        ctx.lineWidth = 2 * s;
        ctx.stroke();
        ctx.restore();
        return true;
      });
    }

    // -- interaction -----------------------------------------------------------------
    _localMouse(e) {
      const r = this.canvas.getBoundingClientRect();
      return { x: e.clientX - r.left, y: e.clientY - r.top };
    }

    _hit(m) {
      const s = this.s || 1;
      let bestNode = null, bestD = Infinity;
      for (const node of this.nodes.values()) {
        const d = Math.hypot(m.x - node.x, m.y - node.y);
        if (d <= node.r + 10 * s && d < bestD) { bestD = d; bestNode = node; }
      }
      if (bestNode) return { type: "node", id: bestNode.id };
      let best = null;
      bestD = 9 * s;
      for (const e of this.edges) {
        for (let k = 1; k <= 12; k++) {
          const p = this._q(e.na, e.ctrl, e.nb, k / 13);
          const d = Math.hypot(m.x - p.x, m.y - p.y);
          if (d < bestD) { bestD = d; best = e; }
        }
      }
      if (best) return { type: "edge", key: best.key, a: best.a, b: best.b };
      return null;
    }

    _mouse(e) {
      const m = this._localMouse(e);
      const hit = this._hit(m);
      const sig = hit ? hit.type + ":" + (hit.id || hit.key) : "";
      if (sig !== this._hoverSig) {
        this._hoverSig = sig;
        this.hover = hit;
        if (this.reduced) this.draw();
      }
      this.canvas.style.cursor = hit ? "pointer" : "default";
      if (this.opts.onHover) this.opts.onHover(hit, m.x, m.y);
    }

    _leave() {
      this.hover = null;
      this._hoverSig = "";
      this.canvas.style.cursor = "default";
      if (this.reduced) this.draw();
      if (this.opts.onHover) this.opts.onHover(null, 0, 0);
    }

    _click(e) {
      const hit = this._hit(this._localMouse(e));
      if (!hit) return;
      if (hit.type === "node") {
        if (this.opts.onNodeClick) this.opts.onNodeClick(hit.id);
      } else if (hit.type === "edge") {
        if (this.opts.onEdgeClick) this.opts.onEdgeClick(hit.key);
      }
    }
  }

  window.SphereViz = SphereViz;
})();
