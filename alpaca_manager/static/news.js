/* News tab (sentiment pipeline) + the "News sentiment" panel under the Markets chart. */
"use strict";

let nwInfo = { scorers: [], granularities: [] };
let nwCharts = [];
let nwPolling = null;

const nwLocal = (d) => {
  const p = Object.fromEntries(new Intl.DateTimeFormat("en-CA", { timeZone: state.status.timezone, year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23" }).formatToParts(d).map((x) => [x.type, x.value]));
  return `${p.year}-${p.month}-${p.day}T${p.hour}:${p.minute}`;
};
const nwDate = (t) => fmtTime(unixIso(t), { year: "numeric" });

/* Score chip on the blue-grey-red scale used for correlations. */
function scoreChip(v) {
  if (v == null) return `<span class="muted">—</span>`;
  const c = corrColor(v);
  return `<span class="score-chip num" style="background:${c.bg};color:${c.fg}">${v >= 0 ? "+" : ""}${v.toFixed(2)}</span>`;
}

async function nwLoadInfo() {
  nwInfo = await api("GET", "/api/news/scorers").catch((e) => { toast(e.message, true); return nwInfo; });
}

function nwRenderForm() {
  const f = $("#nw-form");
  if (f.dataset.ready) {
    // keep the user's inputs; just refresh scorer list
    const cur = f.scorer.value;
    f.scorer.innerHTML = nwInfo.scorers.map((s) => `<option value="${esc(s.key)}">${esc(s.name)}</option>`).join("");
    if (nwInfo.scorers.some((s) => s.key === cur)) f.scorer.value = cur;
    return;
  }
  const now = new Date();
  f.innerHTML = `
    <div class="field"><label>Tickers</label><input name="tickers" value="AAPL, MSFT, NVDA" spellcheck="false">
      <div class="hint"><a href="#" data-nwfill="watch">Watchlist</a> · <a href="#" data-nwfill="pos">My positions</a></div></div>
    <div class="grid2">
      <div class="field"><label>From (${esc(tzShort())})</label><input type="datetime-local" name="start" value="${nwLocal(new Date(now - 90 * 864e5)).slice(0, 10)}T00:00"></div>
      <div class="field"><label>To</label><input type="datetime-local" name="end"><div class="hint">Blank = now</div></div>
      <div class="field"><label>Bucket size</label><select name="granularity">${nwInfo.granularities.map((g) => `<option ${g === "1h" ? "selected" : ""}>${g}</option>`).join("")}<option value="custom">Custom…</option></select></div>
      <div class="field nw-custom hidden"><label>Custom size</label><input name="custom" placeholder="e.g. 30s, 2min, 2h"></div>
    </div>
    <div class="field"><label>Scorer</label><select name="scorer">${nwInfo.scorers.map((s) => `<option value="${esc(s.key)}">${esc(s.name)}</option>`).join("")}</select><div class="hint nw-scorer-desc"></div></div>
    <div class="row-gap"><button class="btn primary" type="submit">Fetch &amp; score</button><button class="btn" type="button" id="nw-view">View stored</button></div>
    <p class="hint">Only ranges not fetched before are downloaded; everything else comes from the database.</p>`;
  f.dataset.ready = "1";
  f.tickers.addEventListener("input", (e) => { e.target.value = e.target.value.toUpperCase(); });
  const desc = () => { $(".nw-scorer-desc", f).textContent = nwInfo.scorers.find((s) => s.key === f.scorer.value)?.description || ""; };
  f.scorer.onchange = desc; desc();
  f.granularity.onchange = () => $(".nw-custom", f).classList.toggle("hidden", f.granularity.value !== "custom");
  f.addEventListener("click", async (e) => {
    const a = e.target.closest("[data-nwfill]");
    if (!a) return;
    e.preventDefault();
    if (a.dataset.nwfill === "watch") f.tickers.value = (await api("GET", "/api/watchlist")).symbols.join(", ");
    else if (state.accountId) {
      const o = await api("GET", `/api/accounts/${state.accountId}/overview`).catch(() => null);
      if (o?.positions?.length) f.tickers.value = o.positions.map((p) => p.symbol).join(", ");
      else toast("No positions in this account", true);
    }
  });
  f.onsubmit = (e) => { e.preventDefault(); nwStartRun($("button[type=submit]", f)); };
  $("#nw-view", f).onclick = () => nwShow(nwParams());
}

function nwParams() {
  const f = $("#nw-form");
  const gran = f.granularity.value === "custom" ? f.custom.value.trim() : f.granularity.value;
  return { tickers: parseSymbols(f.tickers.value), start: f.start.value, end: f.end.value || null, granularity: gran, scorer: f.scorer.value };
}

async function nwStartRun(btn) {
  if (!state.accountId) { toast("Add an account first", true); return; }
  const p = nwParams();
  if (!p.tickers.length) { toast("Enter at least one ticker", true); return; }
  await guard(async () => {
    const r = await api("POST", "/api/news/runs", { account_id: state.accountId, ...p });
    toast(`Run #${r.id} started`);
    nwPoll(r.id, () => nwShow(p));
  }, btn);
}

/* Poll the run list until `runId` finishes, then call `done`. */
function nwPoll(runId, done) {
  clearInterval(nwPolling);
  const tick = async () => {
    const runs = await nwLoadRuns();
    const r = runs.find((x) => x.id === runId);
    if (!r || r.status === "done" || r.status === "failed") {
      clearInterval(nwPolling);
      nwPolling = null;
      if (r?.status === "failed") toast(`Run #${runId} failed: ${r.error}`, true);
      else if (r) { toast(`Run #${runId} done: ${r.new_articles} new articles, ${r.requests} requests`); done?.(r); }
      nwLoadDb();
    }
  };
  nwPolling = setInterval(tick, 1000);
  tick();
}

async function nwLoadRuns() {
  if (!state.accountId) return [];
  const runs = await api("GET", `/api/news/runs?account_id=${state.accountId}`).catch(() => []);
  const box = $("#nw-runs");
  if (!runs.length) { box.innerHTML = `<div class="empty-inline">No runs yet.</div>`; return runs; }
  box.innerHTML = `<table><thead><tr><th>#</th><th>Started</th><th>Tickers</th><th>Range</th><th>Bucket</th><th>Scorer</th><th>Status</th><th class="r">Requests</th><th class="r">New articles</th><th class="r">Scored</th><th class="r">Buckets</th></tr></thead><tbody>${
    runs.map((r) => `<tr class="clickable" data-run="${r.id}"><td>${r.id}</td><td>${nwDate(r.created)}</td>
      <td>${esc(r.tickers.slice(0, 5).join(", "))}${r.tickers.length > 5 ? ` +${r.tickers.length - 5}` : ""}</td>
      <td>${nwDate(r.start)} → ${nwDate(r.end)}</td><td>${esc(r.granularity)}</td><td>${esc(r.scorer)}</td>
      <td>${r.status === "running" || r.status === "queued" ? `<div class="run-prog"><span style="width:${Math.round(r.progress * 100)}%"></span></div><div class="hint">${esc(r.stage || r.status)}</div>`
        : r.status === "failed" ? `<span class="status error" title="${esc(r.error || "")}">failed</span><div class="hint" style="white-space:normal;max-width:260px">${esc(r.error || "")}</div>` : `<span class="status active">done</span>`}</td>
      <td class="r num">${r.requests}</td><td class="r num">${r.new_articles}</td><td class="r num">${r.scored}</td><td class="r num">${r.buckets}</td></tr>`).join("")}</tbody></table>`;
  box.dataset.runs = JSON.stringify(runs);
  return runs;
}
$("#nw-runs").onclick = (e) => {
  const row = e.target.closest("[data-run]");
  if (!row) return;
  const r = JSON.parse($("#nw-runs").dataset.runs || "[]").find((x) => x.id === Number(row.dataset.run));
  if (!r) return;
  const f = $("#nw-form");
  f.tickers.value = r.tickers.join(", ");
  f.start.value = nwLocal(new Date(r.start * 1000));
  f.end.value = nwLocal(new Date(r.end * 1000));
  const preset = [...f.granularity.options].some((o) => o.value === r.granularity);
  f.granularity.value = preset ? r.granularity : "custom";
  if (!preset) f.custom.value = r.granularity;
  f.granularity.onchange();
  const key = nwInfo.scorers.find((s) => s.storage_key === r.scorer)?.key;
  if (key) f.scorer.value = key;
  nwShow(nwParams());
};

async function nwShow(p) {
  if (!state.accountId || !p.tickers.length) return;
  nwCharts.forEach((c) => c.destroy());
  nwCharts = [];
  const combine = $("#nw-combine").checked && p.tickers.length > 1;
  const q = new URLSearchParams({ account_id: state.accountId, tickers: p.tickers.join(","), granularity: p.granularity, scorer: p.scorer, start: p.start, combine });
  if (p.end) q.set("end", p.end);
  let d;
  try { d = await api("GET", `/api/news/series?${q}`); } catch (e) { $("#nw-chart").innerHTML = `<div class="empty-inline error-text">${esc(e.message)}</div>`; return; }
  $("#nw-title").textContent = `Sentiment · ${p.granularity} buckets · ${nwInfo.scorers.find((s) => s.key === p.scorer)?.name || p.scorer}`;
  const metric = $("#nw-metric").value;
  const intraday = !/^1[DW]$/.test(p.granularity);
  const lines = combine ? { "All (article-weighted)": d.combined } : d.series;
  const any = Object.values(lines).some((pts) => pts.length);
  const missing = Object.entries(d.gaps).filter(([, g]) => g.length).map(([t]) => t);
  $("#nw-gaps").innerHTML = missing.length ? `<div class="callout warn small-note">Not fully fetched for this range: ${esc(missing.join(", "))}. Press <b>Fetch &amp; score</b> to fill the gaps.</div>` : "";
  if (d.provider === "demo") $("#nw-gaps").innerHTML += `<div class="callout warn small-note">Demo account: simulated headlines.</div>`;
  if (!any) {
    $("#nw-chart").innerHTML = `<div class="empty-inline">No scored news stored for this selection.</div>`;
    $("#nw-count").innerHTML = ""; $("#nw-tiles").innerHTML = ""; $("#nw-articles").innerHTML = "";
    return;
  }
  const ch = makeChart($("#nw-chart"), { height: 300, intraday, valueFormat: (v) => v.toFixed(2) });
  nwCharts.push(ch);
  Object.entries(lines).forEach(([t, pts], i) => {
    const s = ch.addLine(t, pts.map((x) => ({ t: x.t, v: x[metric] })), combine ? { color: cssVar("--text") } : { slot: i });
    s.applyOptions({ autoscaleInfoProvider: () => ({ priceRange: { minValue: -1, maxValue: 1 } }) });
    if (i === 0) s.createPriceLine({ price: 0, color: cssVar("--muted"), lineWidth: 1, lineStyle: 0, axisLabelVisible: false });
  });
  ch.fit(); ch.renderLegend();
  // Article counts in their own panel (own scale), time-synced.
  const cc = makeChart($("#nw-count"), { height: 110, intraday, valueFormat: (v) => String(Math.round(v)) });
  nwCharts.push(cc);
  const counts = new Map();
  Object.values(lines).forEach((pts) => pts.forEach((x) => counts.set(x.t, (counts.get(x.t) || 0) + x.count)));
  const hs = cc.chart.addHistogramSeries({ color: hexA(cssVar("--muted"), 0.7), priceLineVisible: false, lastValueVisible: false });
  hs.setData([...counts.entries()].sort((a, b) => a[0] - b[0]).map(([t, v]) => ({ time: toChartTime(t), value: v })));
  cc.legend.innerHTML = `<span class="lg-item">Articles per bucket</span>`;
  cc.fit();
  syncTimeScales(ch, cc);
  $("#nw-tiles").innerHTML = Object.entries(lines).map(([t, pts]) => {
    const n = pts.reduce((a, x) => a + x.count, 0);
    const avg = n ? pts.reduce((a, x) => a + x.mean * x.count, 0) / n : null;
    const pos = pts.reduce((a, x) => a + x.pos, 0), neg = pts.reduce((a, x) => a + x.neg, 0);
    return tile(esc(t), avg == null ? "—" : `<span class="${signClass(avg)}">${avg >= 0 ? "+" : ""}${avg.toFixed(2)}</span>`,
      `${n} articles · ${n ? Math.round(pos / n * 100) : 0}% pos · ${n ? Math.round(neg / n * 100) : 0}% neg`);
  }).join("");
  const arts = await api("GET", `/api/news/articles?${new URLSearchParams({ account_id: state.accountId, tickers: p.tickers.join(","), scorer: p.scorer, start: p.start, ...(p.end ? { end: p.end } : {}), limit: 150 })}`).catch(() => []);
  $("#nw-articles").innerHTML = arts.length ? `<table><thead><tr><th>Time</th><th>Score</th><th>Headline</th><th>Tickers</th><th>Source</th></tr></thead><tbody>${
    arts.map((a) => `<tr><td>${fmtTime(unixIso(a.t))}</td><td>${scoreChip(a.score)}</td>
      <td class="msg">${a.url ? `<a href="${esc(a.url)}" target="_blank" rel="noopener noreferrer">${esc(a.headline)}</a>` : esc(a.headline)}</td>
      <td>${esc((a.symbols || []).slice(0, 4).join(", "))}</td><td>${esc(a.source)}</td></tr>`).join("")}</tbody></table>` : `<div class="empty-inline">No articles.</div>`;
}
$("#nw-combine").onchange = () => nwShow(nwParams());
$("#nw-metric").onchange = () => nwShow(nwParams());

async function nwLoadDb() {
  if (!state.accountId) return;
  const c = await api("GET", `/api/news/coverage?account_id=${state.accountId}`).catch(() => null);
  if (!c) return;
  const tickers = Object.keys(c.coverage);
  $("#nw-db").innerHTML = `<b>${c.articles.toLocaleString()}</b> articles stored for ${tickers.length} ticker${tickers.length === 1 ? "" : "s"}
    (${(c.db_bytes / 1048576).toFixed(1)} MB) in <code class="path">${esc(c.db)}</code>`;
}

let nwLoaded = false;
TABS.news = {
  async load() {
    await nwLoadInfo();
    nwRenderForm();
    nwLoadDb();
    const runs = await nwLoadRuns();
    if (!nwLoaded) {
      nwLoaded = true;
      const last = runs.find((r) => r.status === "done");
      if (last) $(`#nw-runs [data-run="${last.id}"]`)?.click();
    }
    const active = runs.find((r) => r.status === "running" || r.status === "queued");
    if (active && !nwPolling) nwPoll(active.id, () => nwShow(nwParams()));
  },
  refresh: null,
};

/* ------------------------------------------------------------------ */
/* Markets: sentiment panel under the price chart                      */
/* ------------------------------------------------------------------ */
const TF_TO_GRAN = { "5Min": "5min", "15Min": "15min", "30Min": "30min", "1Hour": "1h", "1Day": "1D", "1Week": "1W" };

function hideSentPanel() { const h = $("#mk-sent"); h.classList.add("hidden"); h.innerHTML = ""; }

async function renderSentPanel(data, items, main) {
  if (!mk.sent || !main) { hideSentPanel(); return; }
  const req = mkReq; // a newer chart load makes this one stale
  const host = $("#mk-sent");
  host.classList.remove("hidden");
  const gran = TF_TO_GRAN[data.timeframe] || "1D";
  // Which tickers: chart symbols; baskets contribute their members (combined).
  const groups = [];
  for (const it of items) {
    if (it.role === "total") continue;
    if (it.kind === "symbol") groups.push({ label: it.symbol, tickers: [it.symbol], slot: it.slot ?? 0 });
    else { const b = mkBaskets.find((x) => x.id === it.basket_id); if (b) groups.push({ label: b.name, tickers: b.items.map((i) => i.symbol), slot: it.slot ?? 0 }); }
  }
  const first = data.series.find((s) => s.line?.length);
  if (!groups.length || !first) { hideSentPanel(); return; }
  const start = first.line[0].t, end = first.line[first.line.length - 1].t + 1;
  const startIso = new Date(start * 1000).toISOString(), endIso = new Date(end * 1000).toISOString();
  const allTickers = [...new Set(groups.flatMap((g) => g.tickers))];
  host.innerHTML = `<div class="empty-inline">Loading news sentiment…</div>`;
  const results = await Promise.all(groups.map((g) => api("GET", `/api/news/series?${new URLSearchParams({
    account_id: state.accountId, tickers: g.tickers.join(","), granularity: gran, scorer: "lexicon", start: startIso, end: endIso, combine: g.tickers.length > 1 })}`).catch(() => null)));
  if (!mk.sent || req !== mkReq) return;
  const gaps = results.some((r) => r && !r.complete);
  const hasData = results.some((r) => r && Object.values(r.series).some((p) => p.length));
  host.innerHTML = "";
  if (gaps) {
    const note = el(`<div class="sent-note"><span class="muted small">News sentiment isn't ${hasData ? "fully " : ""}scored for this range yet (${esc(gran)} buckets).</span>
      <button class="btn small primary">Score news for this range</button></div>`);
    $("button", note).onclick = (e) => {
      const btn = e.currentTarget; // currentTarget is cleared once the click event ends
      guard(async () => {
        const r = await api("POST", "/api/news/runs", { account_id: state.accountId, tickers: allTickers, start: startIso, end: endIso, granularity: gran, scorer: "lexicon" });
        btn.textContent = "Scoring…";
        nwPoll(r.id, () => { if (mk.sent) loadMarketsChart(); });
      }, btn);
    };
    host.append(note);
  }
  if (!hasData) return;
  const box = el(`<div></div>`);
  host.append(box);
  const sc = makeChart(box, { height: 130, intraday: MK_INTRADAY.has(data.timeframe), valueFormat: (v) => v.toFixed(2) });
  mkCharts.push(sc);
  groups.forEach((g, i) => {
    const r = results[i];
    if (!r) return;
    const pts = g.tickers.length > 1 ? r.combined : r.series[g.tickers[0]];
    if (!pts?.length) return;
    const line = sc.addLine(`${g.label} news sentiment`, pts.map((x) => ({ t: x.t, v: x.mean })),
      groups.length === 1 ? { color: cssVar("--text") } : { slot: g.slot });
    line.applyOptions({ autoscaleInfoProvider: () => ({ priceRange: { minValue: -1, maxValue: 1 } }) });
    if (i === 0) line.createPriceLine({ price: 0, color: cssVar("--muted"), lineWidth: 1, lineStyle: 0, axisLabelVisible: false });
  });
  sc.fit(); sc.renderLegend();
  syncTimeScales(main, sc);
}
