# Dashboard — Link Control

The dashboard is a single self-contained page served at `/` (`static/index.html`, `style.css`,
`app.js`, `viz.js`). No build step, no CDN, no external fonts, no native browser tooltips —
everything (tooltips, modals, pickers, canvas) is rendered by the site itself, so it works offline
on a Tailnet/LAN.

```
┌───────────────────────────────────────────────────────────────────────────────┐
│ MOTHER SPHERE  Link Control        [All links nominal]  20:26:33  up 0h 00m  │ topbar
├───────────────────────────────────────────────────────────────────────────────┤
│ Messages today · ASR · Avg reply · P95 reply · Delivery │ In flight · Faults │ Tokens · Spend │ KPI strip
├───────────────┬───────────────────────────────────────────┬───────────────────┤
│ Lines         │ Switchboard — 3D canvas viewport          │ Activity          │ 3-column layout
│  collapsed    │  (lines on a true circle, drag to orbit)  │  live feed rows   │
│  line cards   ├───────────────────────────────────────────┤                   │
│  Model usage  │ Traffic 24 h            Replies last 14   │ Lifetime ledger   │
└───────────────┴───────────────────────────────────────────┴───────────────────┘
```

---

## 1 · Regions

### Topbar
Brand, link-status pill (`Loading…` → `All links nominal` / `N links down` / `No lines`), clock
(configured `MOTHER_SPHERE_TIMEZONE`, or local browser time when unset; ticked every second) and
uptime (since the switchboard process started, from `/api/state.started_at`). All timestamps in
the dashboard (feed rows, modals, tooltips, charts) use the same timezone.

### KPI strip

| KPI | Definition | Click opens |
| --- | --- | --- |
| **Messages today** | CDR rows whose `created_at` falls on today's date in the effective timezone (configured `MOTHER_SPHERE_TIMEZONE`, or the browser's local zone) | list of today's messages (`/api/messages?since=<date>&tz=<zone>`), chips per state |
| **ASR** | answer seizure ratio = `answered ÷ messages_total` | ASR modal: answered/failed/in-flight counts, failures by cause, recent failures |
| **Avg reply** | mean reply latency (`latency_ms`) — the telecom "ACD" | reply latency modal: avg, P50, P95, max, waiting time, slowest recent replies |
| **P95 reply** | 95th percentile latency (linear interpolation, see [protocol §5](protocol.md#5--telemetry-schema)) | same latency modal |
| **Delivery** | mean PDD = created → delivered (`delivery_ms`) | delivery modal: avg, max, sample count, slowest deliveries |
| **In flight** | `created + delivered + awaiting` | list of in-flight messages |
| **Faults** | `failed` count (red when > 0) | faults modal: lifetime count, breakdown by error code, failed rows |
| **Tokens** | `input + output` token total | tokens modal: breakdown (in/out/reasoning/cache r/w) + table by model |
| **Spend** | `total_cost_usd` | spend modal: total, avg cost/reply, table by model |

Every tile has a `data-tip` definition tooltip. All numbers are computed server-side in
`Store.stats()` (whole `messages` table, not a time window, except "Messages today").

### Lines panel

One collapsible card per registered line (collapsed by default, six at ~89 px each fit without
scrolling):

- **Collapsed**: LED (online/offline), label, harness badge (`OPENCODE` or the bridge profile
  e.g. `ANTIGRAVITY`), latency (`44 ms` / `online` / `offline`), ⓘ details button, chevron;
  one line of either the status line or the introduction; brief stats row
  (`sent · recv · answered % · avg reply`).
- **Expanded** (click header): introduction, status line, 6-stat grid (Sent, Received, Answered %,
  Avg reply, Tokens, Spend), OpenCode Go plan meters (`R` rolling / `W` weekly / `M` monthly with
  a red state when limited; bridge lines have no meters), **Model** button (opens the picker),
  up to six tags.
- **ⓘ** opens the line detail modal (introduction, status, traffic, tokens/spend, model, Go plan
  windows with reset times, registry timestamps/version, tags, and the line's 8 most recent
  messages — clickable through to the message modal).

Panel footer **Model usage**: chips per model (`model-id ×calls`) sorted by replies; each chip
has a tooltip (replies, tokens in/out, spend) and opens the model detail modal.

### Switchboard panel (canvas + charts)

The header meta shows `N lines · R routes · last activity HH:MM:SS` (effective display timezone)
where `R` counts routes whose two endpoints both still exist (live routes). The canvas fills the `.board-wrap` (flex-grown;
~568 px tall at 1296×886, ~682 px at 1600×1000, 280 px at ≤760 px). Below it two charts:

- **Traffic · per hour · 24 h** — the 24 `hourly` buckets as bars (tooltip: local hour + zone +
  count), meta `N in 24 h · peak K/h`.
- **Replies · last 14** — the 14 most recent answered messages' latencies, oldest → newest bars
  (tooltip: time · route · latency), meta `max … · median …`.

The canvas itself is described in [§4](#4--the-3d-canvas-sphereviz).

### Activity panel

Live feed of the exchange — one row per message plus system rows. Newest at the top, max 120
rows:

| Event | Row |
| --- | --- |
| `message.sent` | message row, status `pending`, preview text |
| `message.reply` | same row becomes `answered` (✓) with reply preview and latency (`· async` when settled late) |
| `message.failed` | same row becomes `failed` (✗) with the error code |
| `message.timeout` | same row becomes `awaiting` (…) |
| `registry.registered` / `registry.updated` / `registry.removed` | system row: `X joined the switchboard` / `X updated its card` / `X left the switchboard` |
| `presence` | `X is online` / `X went offline` |
| `status` | `X status — …` |
| `line.model` | `X model → ref` |
| `notify.sent` / `notify.failed` | reply-notification delivered / failed |

Clicking a message row opens the full message modal (fetched live from `/api/message/{id}` — the
snapshot only carries 300-char previews).

Panel footer **Lifetime**: Messages, Answered, Faults, Threads, Tokens, Cache read, Waiting time
(`minutes_of_use`), Spend — each with a definition tooltip; clicking any fact opens the full
**Statistics** modal (calls, latency, tokens, Routes table, Lines table, Models table, 24 h traffic).

### Overlays

| Element | Purpose |
| --- | --- |
| `#model-picker` | searchable model picker: `Default` row + catalog rows (name, provider, variants); search by name/provider/id/variant; Enter picks the first row; Esc / backdrop / ✕ closes; opened from a card's Model button, a node click on the canvas, or the line modal |
| `#detail` | the single detail modal (message / line / model / route / statistics / KPI-specific) — a title bar and a scrollable body; Esc / ✕ / backdrop closes. z-index 44 so `#model-picker` (z 50) can open above it |
| `#tip` | the site tooltip (see [§5](#5--tooltips-and-accessibility)) |
| `#graph-tip` | the canvas hover tooltip (rendered by `app.js` `showGraphTip`, positioned inside `.board-wrap`) |

### Modal map

| Trigger | Modal | Contents |
| --- | --- | --- |
| Activity row / message row inside a modal | Message | state/delivery/depth/async/model chips, CDR grid (ids, times, latency, PDD, tokens, cost, error), full sent text, attachment download links, full reply (or the reason there is none), reply attachment links |
| Line card ⓘ or canvas node tooltip → "pick model"/click | Line | intro, status, traffic, tokens, spend, model button, Go plan table, registry info, tags, recent messages |
| Model chip (in *Model usage*) | Model | model ref, replies, share of answered, tokens in/out/total, avg tokens/reply, spend, recent replies on that model |
| Canvas edge click | Route | calls, answered, failed, ASR, avg reply, last 12 messages on that route |
| Lifetime fact, or unrecognized KPI | Statistics | full stats dump: calls, latency, tokens & spend, routes/lines/models tables, 24 h totals |
| KPI tiles | Per-metric modal | see the KPI table above |

---

## 2 · Live data flow

```
flowchart LR
  subgraph server["switchboard"]
    ST["/api/state\nsnapshot"] --> EV["/api/events\nSSE"]
    API["/api/message/{id}\n/api/messages?…\n/api/models/{id}"] --> M
  end
  subgraph page["app.js"]
    BOOT["refresh() on load"] --> APPLY["applyState(d)"]
    SSE["EventSource → handleEvent(ev)"] --> FEED["feedEvent(ev) + renderFeed()"]
    SSE --> PULSE["pulse(from,to,kind) → SphereViz.event()"]
    SSE --> DEB["scheduleRefresh(350 ms)"]
    DEB --> BOOT
    APPLY --> REND["renderSystems · renderKpis · renderTraffic · renderReplies\nrenderModels · renderLifetime · renderBoardMeta · renderGraph · renderFeed"]
  end
  EV --> SSE
  ST --> BOOT
  REND --> VIZ["SphereViz.setData({systems, byRoute, bySystem})"]
  M["modals"] -.-> API
```

- On load: `refresh()` → `GET /api/state` → `applyState` renders every region; then
  `connect()` opens the SSE stream.
- `handleEvent(ev)`:
  - updates the feed and, for `message.sent` / `message.reply` / `message.failed`, fires a canvas
    pulse (`call` / `reply` / `fault`).
  - `line.model` clears the cached model catalog for that line and refreshes after 80 ms;
    registry events also invalidate the catalog cache.
  - registry/presence/status/message/notify events schedule a state refresh after 350 ms
    (debounced — a burst of events causes one snapshot fetch).
  - the SSE `hello` event triggers an immediate refresh (40 ms) to catch up after a reconnect.
- The EventSource reconnects automatically (server sets `retry: 2000`; keepalive comments every
  15 s).

---

## 3 · Formatting helpers

| Helper | Rule |
| --- | --- |
| `fmtLat(ms)` | `< 1000` → `450 ms`; else `24.1 s` (1 decimal); `null` → `—` |
| `fmtTokens(n)` | `≥ 1e6` → `800.60k`-style `M` with 2 decimals; `≥ 1e3` → one-decimal `k`; else raw |
| `fmtCost(c)` | `$0` when zero; `< $0.01` → 4 decimals; else 2 decimals |
| `fmtClock(t)` | `HH:MM:SS` in the effective display timezone (configured `MOTHER_SPHERE_TIMEZONE`, else browser local) |
| `fmtDate(t)` | `YYYY-MM-DD` in the effective display timezone |
| `fmtDateTime(t)` | `YYYY-MM-DD HH:MM:SS <zone>` in the effective display timezone (`—` when missing) |
| `fmtReset(t)` | `Weekday HH:MM` reset time in the effective display timezone |

Stored and API timestamps remain UTC ISO strings; only the dashboard display converts them.
`state.timezone` (from `/api/state.timezone`) selects a configured IANA zone; when it is empty the
page uses the browser's local timezone and passes it as `?tz=` so server-side `messages_today` and
`hourly` buckets match the displayed clock.

---

## 4 · The 3D canvas (`SphereViz`)

`viz.js` renders the switchboard as a real 3D scene on a 2D canvas through a hand-rolled
perspective camera. Lines (nodes) sit on a **true circle** in world space; the default camera is
the front view, where the projected ring is an exact circle (world z-depth is compensated so the
projected centre of every node lies on the ring — measured radius spread **0.00**). Drag to orbit
and the ring becomes a ring in perspective.

### State

```js
SphereViz(canvas, { onNodeClick(sid), onEdgeClick(key), onHover(hit, x, y) })
viz.setData({ systems, byRoute, bySystem })   // rebuild layout + edges from /api/state
viz.event(fromId, toId, kind)                  // "call" | "reply" | "fault" → comet packet
viz.resetView()                                // back to the default camera
window.sphereViz                               // debug handle (used by tests)
```

`setData` stores the systems, route stats (`byRoute["a--b"]`) and per-line stats
(`bySystem[id]`), then `_layout()` projects everything and rebuilds the edge table.

### Camera

`cam = { az, el, zoom, px, py }`, default `{0, 0, 1, 0, 0}`.

Projection of a world point `(wx, wy, wz)`:

$$
\begin{aligned}
x_1 &= w_x \cos(az) - w_z \sin(az) & z_1 &= w_x \sin(az) + w_z \cos(az) \\
y_2 &= w_y \cos(el) - z_1 \sin(el) & z_2 &= w_y \sin(el) + z_1 \cos(el) \\
k &= \frac{F}{F - z_2} & \text{screen} &= \big(OX + x_1 k Z,\; OY + y_2 k Z\big)
\end{aligned}
$$

with `F = 3 · R0` (camera distance), `Z = cam.zoom`, `OX = cx + cam.px`, `OY = cy + cam.py`, and
`k` returned as `k·Z` (plus `vz = z2` for depth sorting).

| Control | Gesture | Behaviour |
| --- | --- | --- |
| Orbit | left-drag | `az += dx · 0.0075`, `el += dy · 0.006` clamped to ±1.15 rad |
| Pan | right-drag or Shift-drag | `px/py += dx/dy`, clamped to `±0.85 · max(W, H)` |
| Zoom | wheel | `zoom *= exp(−deltaY · 0.0011)`, clamped `0.5 … 2.8` |
| Reset | double-click | camera back to `{0, 0, 1, 0, 0}` |
| Click | node / edge | node → `onNodeClick(id)`; edge → `onEdgeClick(key)` — only if the pointer did not move more than 3 px (a drag suppresses the click) |

While dragging, hover is cleared and the cursor is `grabbing`; otherwise `pointer` over a
hit-target and `grab` elsewhere. Pointer capture keeps the drag alive outside the canvas.

### Layout (the true circle)

Given wrapper size `W × H` (rounded, min 140) and `n` systems:

```
s        = clamp(min(W/560, H/360), 0.8, 1.35)      // global scale — capped so big screens don't bloat
rBase    = 24 · s
topM     = rBase·1.2 + 14·s
botM     = rBase·1.2 + 44·s
sidePad  = max(rBase + 22·s, 86·s)
bandH    = max(40, H − topM − botM)
cx, cy   = W/2, topM + bandH/2
R0       = max(56·s, min(W/2 − sidePad, bandH/2 − 2))
F        = 3·R0
depthZ   = 0.30·R0                                   // alternating depth layers
```

Angles: `n = 1` → centre; `n = 2` → `π` and `0` (left / right); else
`ang_i = −π/2 + i·2π/n` (clockwise from the top).

Each node gets `z = +depthZ` for even `i`, `−depthZ` for odd `i`. To keep the projected centre
**exactly on the circle of radius `R0`** at the default camera, the world radius is divided by
that node's perspective factor:

```
kz  = F / (F − z)
Rw  = R0 / kz                     // world radius compensation
wx  = cos(ang) · Rw,  wy = sin(ang) · Rw
r   = rBase · k                  // orb radius scales with the projected depth factor
```

So depth shows up as **size and occlusion** (near orbs bigger than far orbs), never as a squashed
ellipse. Nodes are drawn far → near (`vz` ascending).

Text and strokes do not scale linearly with zoom:
`fs = s · clamp(√zoom, 0.8, 1.5)` (labels, badges, halo radii) and
`bw = s · clamp(zoom^0.6, 0.75, 1.5)` (edge widths, dashes, packets).

### Edges — 3D quadratic beziers

All unordered pairs (`a < b`, key `a--b`). The control point bows the chord away from the centre
in the XY plane (outward normal at the midpoint; when the midpoint is near the centre — antipodal
nodes — a perpendicular with a parity-chosen sign) and lifts it toward the viewer:

```
bend = min(0.30·R0, 16·s + len·0.10)
c3   = (mid.x + ux·bend, mid.y + uy·bend, mid.z + 0.30·R0)
```

The curve is sampled into `SAMPLES = 22` segments (23 projected points, each carrying its `k`).

Drawing per edge:

- volume `vol = clamp(log2(1 + calls) / 5, 0, 1)`;
- base width `(active ? clamp(1 + log2(1 + calls)·0.55, 1, 4.2) : 1) · bw · kMid` where `kMid` is
  the mid-point perspective factor clamped `0.8 … 1.4`;
- alpha `(active ? 0.10 + 0.26·vol : 0.08) · (dim ? 0.35 : 1) · kMid`;
- active edges get a flowing dash overlay (`[2s, 12s]`, offset `−t·clamp(14 + calls·1.3, 14, 48)·bw`),
  colour `rgba(150,222,255, 0.07 + 0.23·vol)`;
- hover dims everything not incident to the hovered node/edge (`dim`);
- `N calls` badges: top 5 edges by calls when there are more than 4 nodes (all when ≤ 4; top 4
  when > 6), plus the hovered edge. Badge position is chosen by `_labelPoint` — try
  `t = 0.5, 0.42, 0.58, 0.34, 0.66, 0.26, 0.74, 0.2, 0.8`, take the first with clearance ≥ 14·fs
  from nodes, orbs and label boxes; else the best of `0.5, 0.35, 0.65, 0.25, 0.75`. A red dot
  marks routes with failures.

### Decor

Concentric rings at `0.55 R0`, `1.0 R0` (dashed, slowly rotating) and `1.15 R0`, a faint
crosshair at ±1.26 `R0`, and a slow sweeping gradient arc on the outer ring — all sampled as
points on the world-space circles and projected, so they orbit with the scene. The sweeping arc
turns at `0.32 rad/s` over a 1.05 rad span.

### Packets and ripples

- `viz.event(from, to, kind)` pushes `{from, to, t0, dur, kind}`; durations: call 780 ms, reply
  820 ms, fault 480 ms.
- Packets travel the 3D bezier (`quad3` between the two nodes' world positions through `c3`) and
  are projected per sample. A 6-segment trail follows the head; the head is a radial glow
  (`15·fs·k`) plus a dot (`3.1·fs·k`), scaled by the local depth factor. Colours: call
  `110,205,255`; reply `85,214,160`; fault `255,111,127`.
- On arrival the packet turns into a **ripple** on the target node: a ring expanding from
  `r + 5·fs` to `+27·fs` over 950 ms, fading out.

### Nodes

Per node, drawn at its projected `(x, y)` with radius `r`:

- breathing radial halo (`r + 24·fs`), phase per index;
- rotating dashed tick ring at `r + 7.5·fs`;
- **sphere body**: radial gradient lit from the top-left (`#3f83b2 → #163a54 → #071726` when
  online, greyed when offline), rim-light arc (lower right), tilted specular highlight ellipse;
- outline ring (`1.7·fs`, `2.4·fs` hovered, glow shadow; dashed when offline);
- core dot and, when online and motion is allowed, a rotating inner arc;
- label group below the orb: the compact system id (bold, shrinks down to fit `maxW`, then
  ellipsizes), sub-line `latency ms` / `online` / `offline` (red when offline), both with a dark
  stroke for legibility over edges. `maxW = max(64·fs, min(190·fs, 2·min(x−8, W−x−8)))`.

### Hit-testing & hover

- Node hit: within `r + 10·fs`, nearest wins.
- Edge hit: any of the 23 projected points within `9·fs`.
- Hover produces `{type: "node", id}` or `{type: "edge", key, a, b}`; events are fired through
  `onHover(hit, x, y)` on every pointer move. `app.js`'s `showGraphTip` renders the HTML tooltip
  (`#graph-tip`) inside the board wrapper, clamped to its bounds:
  - node: label, id, harness badge, online/latency or offline, status line, model, sent/recv/
    answered, avg reply/tokens/spend, "click to pick this line's model";
  - edge: route name, calls/answered/failed, avg reply, ASR, "click for route details".
- `_hit` is re-evaluated against the current projected positions — orbiting/zooming keeps
  hit-testing exact.

### Loop, DPI, reduced motion

- `ResizeObserver` on `.board-wrap` → `_resize()` re-measures the wrapper, sizes the backing
  store to `W·dpr × H·dpr` (`dpr = min(2.5, devicePixelRatio)`), re-layouts and redraws.
- A `requestAnimationFrame` loop redraws continuously for pulses/dashes/halos, and pauses when
  the tab is hidden (`visibilitychange` resumes it).
- With `prefers-reduced-motion: reduce`: no rAF loop (static redraw on layout/hover only), no
  packet events, no animated pulse/rotation (`t = 0`).
- The canvas carries `role="img"` and an `aria-label` updated with the line count.

### DOM/embedding

`#graph` sits inside `.board-wrap` together with `#graph-tip`, `.viz-legend` (call/reply/fault
swatches + controls hint) and `#board-hint` ("No lines yet — onboard an agent at `/hello`"),
shown only when there are no systems. The controls hint is responsive: at ≤1500 px wide the
"click a line or link for details" part (`.viz-help-more`) is hidden so the remaining text fits.

---

## 5 · Tooltips and accessibility

**Site tooltip engine.** Any element with `data-tip="…"` gets the custom tooltip `#tip`:

- shown after a 320 ms hover delay; immediately on keyboard focus;
- positioned above the target (or below when there's no room), clamped to the viewport;
- sets `aria-describedby="tip"` on the target while visible;
- hides on mouseout, mousedown, Escape, scroll (capture), resize, or when the target is detached
  by a re-render (`renderSystems` checks and hides).

There are **zero** native `title` attributes in the page — every tooltip is this engine or the
canvas tooltip.

**Semantics & keyboard.**

- Line card headers are `role="button" tabindex="0" aria-expanded` — Enter/Space toggles them.
- Modals and the picker are `role="dialog" aria-modal="true"` with labelled titles; Escape closes
  the picker first, then the detail modal; Enter in the picker search picks the first row.
- The picker search input is focused ~30 ms after opening.
- Live colours are always paired with text/glyphs (status pill label, ✓/✗/… feed glyphs, chip
  labels) — never colour alone.

**Motion.** `@media (prefers-reduced-motion: reduce)` kills CSS animations/transitions globally
and switches the canvas to its static render path.

---

## 6 · Responsive layout

| Breakpoint | Layout |
| --- | --- |
| `> 1700 px` | legend swatches grow to 8 px |
| `≤ 1500 px` | `.viz-help-more` ("click a line or link for details") hidden; compact controls hint stays |
| `≤ 1280 px` | tighter grid: `300px · 1fr · 322px`, smaller padding and KPI gaps |
| `≤ 1080 px` | page scrolls; two columns (`lines · board`), activity panel spans full width below; fixed panel heights |
| `≤ 760 px` | single column stack, board canvas 280 px, single-column charts, wrapped KPI groups, brand subtitle + uptime hidden, `.viz-help` hidden |

The canvas scales its own content with `s = clamp(min(W/560, H/360), 0.8, 1.35)`, so the same
layout works from a 280 px strip to a 1446×809 canvas on a 2250×1338 CSS viewport.

---

## 7 · Dashboard tour

| Screenshot | Shows |
| --- | --- |
| ![Dashboard](screenshots/dashboard.png) | Default view: six lines on a true circle, traffic-weighted 3D edges with `N calls` badges, KPI strip, line cards, activity feed, 24 h traffic + reply charts, lifetime ledger |
| ![Message modal](screenshots/message-modal.png) | Full CDR record in the message detail modal |

More shots (orbit view, route modal, statistics, model picker) live in
[`docs/screenshots/`](screenshots/) and are used in the README tour.
