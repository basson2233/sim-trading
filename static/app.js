"use strict";
const $ = (s) => document.querySelector(s);
const $$ = (s) => [...document.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const fmt = (n, d = 2) => n == null || isNaN(n) ? "-" : Number(n).toLocaleString("en-US", {minimumFractionDigits: d, maximumFractionDigits: d});
const fmtPx = (n) => n == null ? "-" : fmt(n, n < 10 ? 3 : 2);
const sign = (n) => (n > 0 ? "+" : "");
const cls = (n) => (n > 0 ? "up" : n < 0 ? "down" : "");
const pct = (n) => n == null ? "-" : `${sign(n)}${fmt(n, 2)}%`;
const tHK = (iso) => iso ? iso.replace("T", " ").slice(0, 19).replace(/\+08:00$/, "") : "-";
const SIDE = {BUY: "買入", SELL: "賣出"}, TYPE = {MARKET: "市價", LIMIT: "限價"};
const STATUS = {FILLED: "已成交", PENDING: "等待成交", CANCELLED: "已取消"};
const SESSION_LABEL = {PRE: "盤前", RTH: "日盤", AFTER: "盤後", OVERNIGHT: "夜盤", CLOSED: "休市"};
const QUICK = ["AAPL", "TSLA", "NVDA", "MSFT", "GOOGL", "AMZN", "META", "JPM", "SPY"];
const RANGES = [["1D", "1日"], ["5D", "5日"], ["1M", "1個月"], ["6M", "6個月"], ["1Y", "1年"], ["5Y", "5年"]];

const state = {
  user: null,
  symbol: (() => { const s = localStorage.getItem("simSymbol") || "AAPL"; return s.endsWith(".HK") ? "AAPL" : s; })(),
  quote: null, range: "1M", side: "BUY", type: "MARKET", hist: "trades",
  portfolio: null, chart: null,
  session: null, // PRE | RTH | AFTER | CLOSED
  hotSymbols: null,
  hotTab: "most_active",
};

async function api(path, opts = {}) {
  const res = await fetch(path, {headers: {"Content-Type": "application/json"}, ...opts,
    body: opts.body ? JSON.stringify(opts.body) : undefined});
  const data = await res.json().catch(() => ({}));
  if (res.status === 401 && !opts.noRedirect) { location.href = "/login"; throw new Error("請先登入"); }
  if (!res.ok) throw new Error(data.detail ? (typeof data.detail === "string" ? data.detail : "輸入有誤") : `HTTP ${res.status}`);
  return data;
}
const U = () => "/api/me";

function toast(msg) {
  const t = $("#toast"); t.textContent = msg; t.classList.remove("hidden");
  clearTimeout(toast._t); toast._t = setTimeout(() => t.classList.add("hidden"), 3000);
}

// ---------------------------------------------------------------- session
async function logout() {
  try { await api("/api/auth/logout", {method: "POST"}); } catch {}
  location.href = "/login";
}
function applyMe(me) {
  state.user = me.username;
  state.hasPassword = !!me.has_password;
  state.email = me.email || "";
  state.userId = me.id;
  $("#userName").textContent = me.username;
  const idLab = $("#userIdLabel");
  if (idLab) idLab.textContent = me.id != null ? `ID ${me.id}` : "";
  $("#userEmail").textContent = "";  // privacy: never show email in header
  $("#changePwBtn").textContent = state.hasPassword ? "更改密碼" : "設定密碼";
}
function openPw(show) {
  $("#pwModal").classList.toggle("hidden", !show);
  if (show) {
    $("#pwForm").reset(); $("#pwMsg").textContent = "";
    $("#pwTitle").textContent = state.hasPassword ? "更改密碼" : "設定密碼";
    $("#pwCurRow").classList.toggle("hidden", !state.hasPassword);
    (state.hasPassword ? $("#pwCur") : $("#pwNew")).focus();
  }
}
async function changePw(e) {
  e.preventDefault();
  const m = $("#pwMsg");
  if ($("#pwNew").value !== $("#pwNew2").value) { m.className = "msg err"; m.textContent = "❌ 兩次輸入嘅新密碼唔一樣"; return; }
  const body = {new_password: $("#pwNew").value, new_password_confirm: $("#pwNew2").value};
  if (state.hasPassword) body.current_password = $("#pwCur").value;
  try {
    await api("/api/auth/change-password", {method: "POST", body});
    openPw(false); state.hasPassword = true; $("#changePwBtn").textContent = "更改密碼";
    toast("密碼已更改 ✅");
  } catch (err) { m.className = "msg err"; m.textContent = "❌ " + err.message; }
}
function openEmail(show) {
  $("#emailModal").classList.toggle("hidden", !show);
  if (show) { $("#emailForm").reset(); $("#emMsg").textContent = ""; $("#emEmail").value = state.email || ""; $("#emPw").focus(); }
}
async function changeEmail(e) {
  e.preventDefault();
  const m = $("#emMsg");
  try {
    await api("/api/auth/change-email", {method: "POST", body: {current_password: $("#emPw").value, email: $("#emEmail").value.trim()}});
    state.email = $("#emEmail").value.trim().toLowerCase();
    $("#userEmail").textContent = "";
    openEmail(false); toast("電郵已更改 ✅");
  } catch (err) { m.className = "msg err"; m.textContent = "❌ " + err.message; }
}


// ---------------------------------------------------------------- market session (extended hours)
function sessionTagHtml(session) {
  if (!session || !SESSION_LABEL[session]) return "";
  return `<span class="pill session ${esc(session)}">${SESSION_LABEL[session]}</span>`;
}
function marketAllows() {
  // Unknown session → keep prior RTH-like UX until API responds
  // RTH: market + limit; PRE/AFTER/CLOSED: limit only
  if (!state.session) return true;
  return state.session === "RTH";
}
function applySessionUi() {
  const sess = state.session;
  const badge = $("#sessionBadge");
  if (badge) {
    const label = SESSION_LABEL[sess] || "…";
    badge.textContent = "時段：" + label;
    badge.className = "badge session" + (sess ? " " + sess : "");
  }
  const warn = $("#sessionWarn");
  if (warn) warn.classList.toggle("hidden", !(sess === "PRE" || sess === "AFTER" || sess === "OVERNIGHT"));
  const note = $("#extHoursNote");
  if (note) note.classList.toggle("hidden", !(sess === "PRE" || sess === "AFTER" || sess === "OVERNIGHT" || sess === "CLOSED"));
  const overnight = $("#overnightNote");
  if (overnight) {
    overnight.classList.toggle("hidden", false);
    overnight.textContent = "支援盤前／盤後／夜盤（限價）";
  }

  const mktBtn = $("#typeSeg button[data-v=MARKET]");
  const limBtn = $("#typeSeg button[data-v=LIMIT]");
  const allowMkt = marketAllows();
  if (mktBtn) {
    mktBtn.disabled = !allowMkt;
    if (!allowMkt) {
      mktBtn.classList.remove("on");
      if (limBtn) limBtn.classList.add("on");
      if (state.type === "MARKET") {
        state.type = "LIMIT";
        const limRow = $("#limitRow");
        if (limRow) limRow.classList.remove("hidden");
        if (state.quote && $("#oLimit") && !$("#oLimit").value) $("#oLimit").value = state.quote.price;
        updateEstimate();
      }
    } else {
      mktBtn.disabled = false;
    }
  }
}
async function fetchMarketSession() {
  try {
    const data = await api("/api/market/session");
    state.session = data.session || null;
    applySessionUi();
  } catch (e) {
    // keep last known session; badge stays as-is
  }
}

// ---------------------------------------------------------------- quote + chart
async function loadSymbol(sym) {
  try {
    const q = await api(`/api/quote?symbol=${encodeURIComponent(sym)}`);
    state.quote = q; state.symbol = q.symbol; localStorage.setItem("simSymbol", q.symbol);
    renderQuote(); updateOrderForm(true); loadChart();
  } catch (e) { toast(e.message); }
}
async function refreshQuote() {
  if (!state.symbol) return;
  try { state.quote = await api(`/api/quote?symbol=${encodeURIComponent(state.symbol)}`); renderQuote(); updateEstimate(); } catch {}
}
function fmtExtSlot(label, px, chg, chgPct, active, emptyText, isRef) {
  const actCls = active ? " is-now" : "";
  if (px == null) {
    return `<div class="quote-ext-item${actCls}"><span class="quote-ext-lbl">${esc(label)}</span><span class="muted">${esc(emptyText || "暫無數據")}</span></div>`;
  }
  const c = cls(chg || 0);
  const pxTxt = `${isRef ? "參考 " : ""}${fmtPx(px)}`;
  const chgTxt = `${sign(chg || 0)}${fmtPx(chg || 0)} (${pct(chgPct || 0)})`;
  return `<div class="quote-ext-item${actCls}"><span class="quote-ext-lbl">${esc(label)}</span><b>${esc(pxTxt)}</b><span class="${c}">${esc(chgTxt)}</span></div>`;
}
function renderQuote() {
  const q = state.quote; if (!q) return;
  const lot = q.market === "HK" ? `・每手 ${q.lot_size} 股${q.lot_size_known ? "" : "（假設）"}` : "";
  const activeSess = q.session || state.session || "RTH";
  const sessPill = sessionTagHtml(activeSess);
  const regPx = q.regular_price != null ? q.regular_price : q.price;
  const regChg = q.regular_change != null ? q.regular_change : q.change;
  const regPct = q.regular_change_pct != null ? q.regular_change_pct : q.change_pct;
  const extRowHtml = q.market === "US"
    ? `<div class="quote-ext-row">` +
        fmtExtSlot("日盤", regPx, regChg, regPct, activeSess === "RTH", "暫無") +
        fmtExtSlot("盤前", q.pre_price, q.pre_change, q.pre_change_pct, activeSess === "PRE", "暫無數據") +
        fmtExtSlot("盤後", q.post_price, q.post_change, q.post_change_pct, activeSess === "AFTER", "未開盤／暫無") +
        fmtExtSlot("夜盤", q.overnight_price, q.overnight_change, q.overnight_change_pct, activeSess === "OVERNIGHT", "盤後收盤參考", !!q.overnight_is_ref) +
      `</div>`
    : "";
  $("#quoteHead").innerHTML = `
    <span class="name">${esc(q.name)} <span class="muted">${esc(q.symbol)}</span></span>
    <span class="px ${cls(q.change)}">${fmtPx(q.price)}</span>
    <span class="${cls(q.change)}">${sign(q.change)}${fmtPx(q.change)} (${pct(q.change_pct)})</span>
    ${sessPill}
    <span class="muted">${q.currency}${lot}・${q.source === "yahoo" ? "Yahoo Finance（或有延遲）" : "⚠️ 模擬價格"}</span>
    ${extRowHtml}`;
  setSourceBadge(q.source);
}
function setSourceBadge(src) {
  const b = $("#sourceBadge");
  b.className = "badge " + (src === "yahoo" ? "live" : "sim");
  b.textContent = src === "yahoo" ? "報價來源：Yahoo Finance（延遲報價）" : "報價來源：模擬價格（離線）";
}
async function loadChart() {
  $("#chartMsg").textContent = "載入中…";
  try {
    const h = await api(`/api/history?symbol=${encodeURIComponent(state.symbol)}&range=${state.range}`);
    state.chart = h; $("#chartMsg").textContent = h.points.length ? "" : "暫時冇圖表數據";
    drawChart();
  } catch (e) { state.chart = null; drawChart(); $("#chartMsg").textContent = e.message; }
}
function drawChart(hoverX) {
  const cv = $("#chart"), ctx = cv.getContext("2d"), dpr = window.devicePixelRatio || 1;
  const W = cv.clientWidth, H = cv.clientHeight;
  cv.width = W * dpr; cv.height = H * dpr; ctx.setTransform(dpr, 0, 0, dpr, 0, 0); ctx.clearRect(0, 0, W, H);
  const h = state.chart; if (!h || !h.points.length) return;
  const pts = h.points, ys = pts.map((p) => p[1]);
  let lo = Math.min(...ys), hi = Math.max(...ys); if (lo === hi) { lo *= 0.99; hi *= 1.01; }
  const pad = (hi - lo) * 0.08; lo -= pad; hi += pad;
  const L = 8, R = 64, T = 10, B = 26, cw = W - L - R, ch = H - T - B;
  const x = (i) => L + (pts.length === 1 ? cw / 2 : (i / (pts.length - 1)) * cw);
  const y = (v) => T + (1 - (v - lo) / (hi - lo)) * ch;
  const base = state.range === "1D" && h.prev_close ? h.prev_close : ys[0];
  const up = ys[ys.length - 1] >= base, col = up ? "#16c784" : "#ea3943";
  ctx.font = "11px sans-serif"; ctx.fillStyle = "#8b97a7"; ctx.strokeStyle = "#263040"; ctx.lineWidth = 1;
  for (let k = 0; k <= 4; k++) {
    const v = lo + ((hi - lo) * k) / 4, yy = y(v);
    ctx.beginPath(); ctx.moveTo(L, yy); ctx.lineTo(L + cw, yy); ctx.stroke();
    ctx.fillText(fmtPx(v), L + cw + 6, yy + 4);
  }
  const intraday = state.range === "1D" || state.range === "5D";
  const lab = (t) => { const d = new Date(t * 1000);
    const o = {timeZone: pts[0] && state.symbol.endsWith(".HK") ? "Asia/Hong_Kong" : "America/New_York"};
    return intraday ? d.toLocaleString("zh-HK", {...o, month: state.range === "5D" ? "numeric" : undefined, day: state.range === "5D" ? "numeric" : undefined, hour: "2-digit", minute: "2-digit", hour12: false})
      : d.toLocaleDateString("zh-HK", {...o, year: state.range === "5Y" ? "numeric" : undefined, month: "numeric", day: "numeric"}); };
  for (let k = 0; k < 5; k++) {
    const i = Math.round((k / 4) * (pts.length - 1)); const s = lab(pts[i][0]);
    const tw = ctx.measureText(s).width; ctx.fillText(s, Math.min(Math.max(x(i) - tw / 2, L), L + cw - tw), H - 8);
  }
  if (state.range === "1D" && h.prev_close) {
    ctx.setLineDash([4, 4]); ctx.strokeStyle = "#8b97a7"; ctx.beginPath();
    ctx.moveTo(L, y(h.prev_close)); ctx.lineTo(L + cw, y(h.prev_close)); ctx.stroke(); ctx.setLineDash([]);
  }
  const g = ctx.createLinearGradient(0, T, 0, T + ch); g.addColorStop(0, up ? "rgba(22,199,132,.28)" : "rgba(234,57,67,.28)"); g.addColorStop(1, "rgba(0,0,0,0)");
  ctx.beginPath(); pts.forEach((p, i) => (i ? ctx.lineTo(x(i), y(p[1])) : ctx.moveTo(x(i), y(p[1]))));
  ctx.strokeStyle = col; ctx.lineWidth = 1.8; ctx.stroke();
  ctx.lineTo(x(pts.length - 1), T + ch); ctx.lineTo(x(0), T + ch); ctx.closePath(); ctx.fillStyle = g; ctx.fill();
  const tip = $("#chartTip");
  if (hoverX == null || hoverX < L || hoverX > L + cw) { tip.classList.add("hidden"); return; }
  const i = Math.round(((hoverX - L) / cw) * (pts.length - 1)), p = pts[i];
  ctx.strokeStyle = "#8b97a7"; ctx.lineWidth = 1; ctx.beginPath(); ctx.moveTo(x(i), T); ctx.lineTo(x(i), T + ch); ctx.stroke();
  ctx.fillStyle = col; ctx.beginPath(); ctx.arc(x(i), y(p[1]), 4, 0, 7); ctx.fill();
  tip.innerHTML = `${esc(lab(p[0]))}<br><b>${fmtPx(p[1])}</b> ${h.currency || ""}`;
  tip.classList.remove("hidden"); tip.style.left = Math.min(x(i) + 10, W - 120) + "px"; tip.style.top = "8px";
}

// ---------------------------------------------------------------- order form
function lot() { return state.quote ? state.quote.lot_size : 1; }
function updateOrderForm(resetQty) {
  const q = state.quote; if (!q) return;
  $("#oSymbol").value = `${q.symbol}  ${q.name}`;
  if (resetQty) $("#oQty").value = q.market === "HK" ? q.lot_size : 1;
  $("#oQty").step = lot(); $("#oQty").min = lot();
  $("#lotHint").textContent = q.market === "HK" ? `港股按手買賣：每手 ${q.lot_size} 股${q.lot_size_known ? "" : "（未知每手股數，假設 100）"}` : "美股最少 1 股";
  if (state.type === "LIMIT" && !$("#oLimit").value) $("#oLimit").value = q.price;
  updateEstimate();
}
function updateEstimate() {
  const q = state.quote; if (!q) return;
  const qty = Number($("#oQty").value) || 0;
  const px = state.type === "LIMIT" ? Number($("#oLimit").value) || 0 : q.price;
  const amt = qty * px, p = state.portfolio;
  const acct = p && p.accounts.find((a) => a.currency === q.currency);
  const pos = p && p.positions.find((x) => x.symbol === q.symbol);
  const lots = q.market === "HK" && q.lot_size ? `（${fmt(qty / q.lot_size, qty % q.lot_size ? 2 : 0)} 手）` : "";
  $("#estimate").innerHTML = `
    <div>預計${state.side === "BUY" ? "金額" : "收入"}：<b>${q.currency} ${fmt(amt)}</b> ${lots}</div>
    <div class="muted">${state.type === "MARKET" ? "以現價" : "以限價"} ${fmtPx(px)} 計・免手續費</div>
    <div class="muted">可用現金：${q.currency} ${acct ? fmt(acct.available) : "-"}　可賣股數：${pos ? fmt(pos.available_qty, 0) : 0}</div>`;
  const b = $("#submitBtn");
  b.textContent = `確認${SIDE[state.side]}`; b.className = "btn big " + (state.side === "BUY" ? "primary" : "sellmode");
}
let pendingOrderBody = null;
let reasonEditTarget = null; // { kind: "order"|"trade", id }

function reasonCellHtml(kind, id, reason) {
  const text = reason ? esc(reason) : "—";
  return `<td class="reason-cell"><span class="reason-text">${text}</span> ` +
    `<button type="button" class="btn ghost small" data-edit-reason="${kind}" data-edit-id="${id}" ` +
    `data-edit-current="${esc(reason || "")}">改</button></td>`;
}

function applyReasonModalChrome(mode) {
  const title = $("#reasonTitle");
  const hint = $("#reasonHint");
  const help = $("#reasonHelp");
  const skip = $("#reasonSkip");
  const confirm = $("#reasonConfirm");
  if (mode === "edit") {
    if (title) title.textContent = "編輯交易理由";
    if (hint) hint.textContent = "可以補寫、修改或清空呢筆交易理由（最多 500 字）。留空再儲存即清空。";
    if (help) help.textContent = "可留空清空；最多 500 字。";
    if (skip) skip.classList.add("hidden");
    if (confirm) confirm.textContent = "儲存";
  } else {
    if (title) title.textContent = "交易理由（可選）";
    if (hint) hint.textContent = "落單前可以寫低點解今次買／賣（可選／可跳過）。方便之後回顧同教材反思。";
    if (help) help.textContent = "可留空或跳過；填咗會一齊送出（最多 500 字）。取消就唔會落單";
    if (skip) skip.classList.remove("hidden");
    if (confirm) confirm.textContent = "確認落單";
  }
}

function openReasonModal(show) {
  const m = $("#reasonModal");
  if (!m) return;
  m.classList.toggle("hidden", !show);
  if (show) {
    const isEdit = !!reasonEditTarget;
    applyReasonModalChrome(isEdit ? "edit" : "place");
    const msg = $("#reasonMsg");
    if (msg) { msg.className = "msg"; msg.textContent = ""; }
    const ta = $("#reasonText");
    if (ta) {
      if (!isEdit) ta.value = "";
      setTimeout(() => ta.focus(), 0);
    }
  } else {
    pendingOrderBody = null;
    reasonEditTarget = null;
    applyReasonModalChrome("place");
  }
}

function openEditReasonModal(kind, id, current) {
  pendingOrderBody = null;
  reasonEditTarget = { kind, id };
  const ta = $("#reasonText");
  if (ta) ta.value = current || "";
  openReasonModal(true);
}

function submitOrder(ev) {
  ev.preventDefault();
  const q = state.quote; if (!q) return;
  const qty = Number($("#oQty").value);
  const msg = $("#orderMsg");
  if (!qty || qty <= 0) {
    msg.className = "msg err";
    msg.textContent = "❌ 請輸入有效數量";
    return;
  }
  if (state.type === "MARKET" && !marketAllows()) {
    msg.className = "msg err";
    msg.textContent = "❌ 延長時段／休市只接受限價單";
    applySessionUi();
    return;
  }
  const body = {symbol: q.symbol, side: state.side, type: state.type, qty};
  if (state.type === "LIMIT") body.limit_price = Number($("#oLimit").value);
  reasonEditTarget = null;
  pendingOrderBody = body;
  const ta = $("#reasonText");
  if (ta) ta.value = "";
  openReasonModal(true);
}

async function confirmReasonOrder(ev) {
  if (ev) ev.preventDefault();
  const msg = $("#reasonMsg");
  const reason = ($("#reasonText").value || "").trim();
  if (reason.length > 500) {
    msg.className = "msg err";
    msg.textContent = "❌ 理由太長（最多 500 字）";
    return;
  }
  const confirmBtn = $("#reasonConfirm");
  const skipBtn = $("#reasonSkip");
  const submitBtn = $("#submitBtn");
  if (confirmBtn) confirmBtn.disabled = true;
  if (skipBtn) skipBtn.disabled = true;
  if (submitBtn) submitBtn.disabled = true;
  try {
    if (reasonEditTarget) {
      const { kind, id } = reasonEditTarget;
      const path = kind === "trade"
        ? `${U()}/trades/${id}/reason`
        : `${U()}/orders/${id}/reason`;
      await api(path, { method: "PATCH", body: { reason } });
      openReasonModal(false);
      toast("交易理由已更新");
      refreshAccount();
      return;
    }
    const body = pendingOrderBody;
    const orderMsg = $("#orderMsg");
    if (!body) { openReasonModal(false); return; }
    const payload = {...body};
    if (reason) payload.reason = reason;
    const o = await api(`${U()}/orders`, {method: "POST", body: payload});
    openReasonModal(false);
    orderMsg.className = "msg ok";
    orderMsg.textContent = o.status === "FILLED"
      ? `✅ 已成交：${SIDE[o.side]} ${o.symbol} ${fmt(o.qty, 0)} 股 @ ${fmtPx(o.fill_price)}`
      : `⏳ 限價單已提交，等待成交（${SIDE[o.side]} ${fmt(o.qty, 0)} 股 @ ${fmtPx(o.limit_price)}）`;
    refreshAccount();
    if (tradeAiCtrl && aiCompanionOn) {
      tradeAiCtrl.setAction("analyzing");
      const verb = o.side === "BUY" ? "買入" : "賣出";
      const note = o.status === "FILLED"
        ? `收到您剛${verb} ${fmt(o.qty, 0)} 股 ${o.symbol}（成交價 $${fmtPx(o.fill_price)}），已為您更新下方持倉與回報率！`
        : `已收到您的 ${o.symbol} 限價掛單，到價將自動撮合成交。`;
      tradeAiCtrl.appendMessage("assistant", note);
      tradeAiCtrl.speak(note);
    }
  } catch (e) {
    msg.className = "msg err";
    msg.textContent = "❌ " + e.message;
  } finally {
    if (confirmBtn) confirmBtn.disabled = false;
    if (skipBtn) skipBtn.disabled = false;
    if (submitBtn) submitBtn.disabled = false;
  }
}

// ---------------------------------------------------------------- account
function renderSummary(p) {
  const t = p.total;
  const usdAccounts = (p.accounts || []).filter((a) => a.currency === "USD");
  const acctCard = (a) => `<div class="card"><h4>美元帳戶（美股）</h4>
    <div class="big">USD ${fmt(a.equity)}</div>
    <div class="kv"><span>現金</span><span>${fmt(a.cash)}</span><span>可用現金</span><span>${fmt(a.available)}</span>
    <span>持倉市值</span><span>${fmt(a.market_value)}</span>
    <span>未實現盈虧</span><span class="${cls(a.unrealized_pnl)}">${sign(a.unrealized_pnl)}${fmt(a.unrealized_pnl)}</span>
    <span>已實現盈虧</span><span class="${cls(a.realized_pnl)}">${sign(a.realized_pnl)}${fmt(a.realized_pnl)}</span>
    <span>回報率</span><span class="${cls(a.return_pct)}">${pct(a.return_pct)}</span></div></div>`;
  $("#summaryCards").innerHTML = `<div class="card"><h4>總資產（美元）</h4>
    <div class="big">USD ${fmt(t.equity)}</div>
    <div class="kv"><span>總盈虧</span><span class="${cls(t.pnl)}">${sign(t.pnl)}${fmt(t.pnl)}</span>
    <span>總回報率</span><span class="${cls(t.return_pct)}">${pct(t.return_pct)}</span>
    <span>初始資金</span><span>USD ${fmt(t.initial)}</span></div></div>` +
    usdAccounts.map(acctCard).join("");
  syncFullscreenPortfolio(p);
}
function renderPositions(p) {
  const rows = p.positions.map((x) => `<tr>
    <td class="l"><span class="sym" data-sym="${esc(x.symbol)}">${esc(x.symbol)}</span></td><td class="l">${esc(x.name)}</td>
    <td>${x.currency}</td><td>${fmt(x.qty, 0)}${x.reserved_qty ? ` <small class="muted">(凍結 ${fmt(x.reserved_qty, 0)})</small>` : ""}</td>
    <td>${fmtPx(x.avg_cost)}</td><td>${fmtPx(x.price)} <small class="${cls(x.day_change_pct)}">${pct(x.day_change_pct)}</small></td>
    <td>${fmt(x.market_value)}</td>
    <td class="${cls(x.unrealized_pnl)}">${sign(x.unrealized_pnl)}${fmt(x.unrealized_pnl)} (${pct(x.unrealized_pnl_pct)})</td>
    <td><button class="btn ghost small" data-sell="${esc(x.symbol)}" data-qty="${x.available_qty}">賣出</button></td></tr>`).join("");
  $("#posTable").innerHTML = `<tr><th class="l">代號</th><th class="l">名稱</th><th>貨幣</th><th>數量</th><th>平均成本</th><th>現價</th><th>市值</th><th>未實現盈虧</th><th></th></tr>` +
    (rows || `<tr><td colspan="9" class="empty">暫時未有持倉，揀隻股票買入試吓！</td></tr>`);
}
function renderOpen(list) {
  const rows = list.map((o) => `<tr><td class="l">#${o.id}</td><td class="l">${tHK(o.created_at_iso)}</td>
    <td class="l"><span class="sym" data-sym="${esc(o.symbol)}">${esc(o.symbol)}</span></td><td><span class="pill ${o.side}">${SIDE[o.side]}</span></td>
    <td>${TYPE[o.type]}${sessionTagHtml(o.session)}</td><td>${fmt(o.qty, 0)}</td><td>${fmtPx(o.limit_price)}</td>
    ${reasonCellHtml("order", o.id, o.reason)}
    <td><button class="btn ghost small" data-cancel="${o.id}">取消</button></td></tr>`).join("");
  $("#openTable").innerHTML = `<tr><th class="l">單號</th><th class="l">時間 (HKT)</th><th class="l">代號</th><th>方向</th><th>類型</th><th>數量</th><th>限價</th><th class="l">理由</th><th></th></tr>` +
    (rows || `<tr><td colspan="9" class="empty">冇未成交訂單</td></tr>`);
}
async function renderHistory() {
  if (!state.user) return;
  if (state.hist === "trades") {
    const list = await api(`${U()}/trades`);
    const rows = list.map((t) => `<tr><td class="l">${tHK(t.executed_at_iso)}</td>
      <td class="l"><span class="sym" data-sym="${esc(t.symbol)}">${esc(t.symbol)}</span></td><td class="l">${esc(t.name)}</td>
      <td><span class="pill ${t.side}">${SIDE[t.side]}</span></td><td>${fmt(t.qty, 0)}</td><td>${fmtPx(t.price)}</td>
      <td>${t.currency} ${fmt(t.amount)}</td>
      <td class="${cls(t.realized_pnl)}">${t.realized_pnl == null ? "-" : sign(t.realized_pnl) + fmt(t.realized_pnl)}</td>
      <td>${t.price_source === "yahoo" ? "Yahoo" : "模擬"}${sessionTagHtml(t.session)}</td>
      ${reasonCellHtml("trade", t.id, t.reason)}</tr>`).join("");
    $("#histTable").innerHTML = `<tr><th class="l">成交時間 (HKT)</th><th class="l">代號</th><th class="l">名稱</th><th>方向</th><th>數量</th><th>成交價</th><th>金額</th><th>已實現盈虧</th><th>價格來源</th><th class="l">理由</th></tr>` +
      (rows || `<tr><td colspan="10" class="empty">暫時未有成交</td></tr>`);
  } else {
    const list = await api(`${U()}/orders`);
    const rows = list.map((o) => `<tr><td class="l">#${o.id}</td><td class="l">${tHK(o.created_at_iso)}</td>
      <td class="l"><span class="sym" data-sym="${esc(o.symbol)}">${esc(o.symbol)}</span></td>
      <td><span class="pill ${o.side}">${SIDE[o.side]}</span></td><td>${TYPE[o.type]}${sessionTagHtml(o.session)}</td><td>${fmt(o.qty, 0)}</td>
      <td>${o.limit_price == null ? "-" : fmtPx(o.limit_price)}</td><td>${o.fill_price == null ? "-" : fmtPx(o.fill_price)}</td>
      <td><span class="pill ${o.status}">${STATUS[o.status]}</span></td>
      ${reasonCellHtml("order", o.id, o.reason)}
      <td class="l">${tHK(o.updated_at_iso)}</td></tr>`).join("");
    $("#histTable").innerHTML = `<tr><th class="l">單號</th><th class="l">落單時間 (HKT)</th><th class="l">代號</th><th>方向</th><th>類型</th><th>數量</th><th>限價</th><th>成交價</th><th>狀態</th><th class="l">理由</th><th class="l">更新時間</th></tr>` +
      (rows || `<tr><td colspan="11" class="empty">暫時未有訂單</td></tr>`);
  }
}
async function refreshAccount() {
  if (!state.user) return;
  try {
    const [p, open] = await Promise.all([api(`${U()}/portfolio`), api(`${U()}/orders?status=PENDING`)]);
    state.portfolio = p; renderSummary(p); renderPositions(p); renderOpen(open); updateEstimate(); renderHistory();
  } catch (e) { toast(e.message); }
}

// ---------------------------------------------------------------- leaderboard
async function loadLeaderboard() {
  try {
    const lb = await api("/api/leaderboard");
    $("#lbNote").textContent = `以美元為基準貨幣計算總資產同回報率。更新時間：${tHK(lb.as_of)} HKT　·　撳用戶名可睇持倉同成交`;
    const rows = lb.rows.map((r) => `<tr class="rank${r.rank} ${r.username === state.user ? "me" : ""}">
      <td class="l">${r.rank <= 3 ? ["🥇", "🥈", "🥉"][r.rank - 1] : r.rank}</td>
      <td class="l">${r.id != null ? r.id : "—"}</td>
      <td class="l"><button type="button" class="user-link" data-view-user="${esc(r.username)}">${esc(r.username)}</button>${r.username === state.user ? "（你）" : ""}</td>
      <td class="${cls(r.return_pct)}"><b>${sign(r.return_pct)}${fmt(r.return_pct, 3)}%</b></td><td>USD ${fmt(r.equity)}</td>
      <td class="${cls(r.pnl)}">${sign(r.pnl)}${fmt(r.pnl)}</td><td>${r.positions}</td><td>${r.trades}</td></tr>`).join("");
    $("#lbTable").innerHTML = `<tr><th class="l">排名</th><th class="l">ID</th><th class="l">用戶</th><th>總回報率</th><th>總資產（美元）</th><th>總盈虧 (USD)</th><th>持倉數</th><th>成交次數</th></tr>` +
      (rows || `<tr><td colspan="8" class="empty">暫時未有用戶</td></tr>`);
  } catch (e) { toast(e.message); }
}

function openUserView(show) {
  const m = $("#userViewModal");
  if (!m) return;
  m.classList.toggle("hidden", !show);
}

async function viewUserPortfolio(username) {
  if (!username) return;
  openUserView(true);
  $("#uvTitle").textContent = `${username} 嘅持倉`;
  $("#uvSummary").textContent = "載入中…";
  $("#uvPosTable").innerHTML = "";
  $("#uvTradeTable").innerHTML = "";
  try {
    const v = await api(`/api/users/${encodeURIComponent(username)}/view`);
    const t = v.total || {};
    $("#uvTitle").textContent = `${v.username} 嘅持倉`;
    $("#uvSummary").innerHTML =
      `總資產 <b>USD ${fmt(t.equity)}</b>　·　總盈虧 <b class="${cls(t.pnl)}">${sign(t.pnl)}${fmt(t.pnl)}</b>　·　回報率 <b class="${cls(t.return_pct)}">${pct(t.return_pct)}</b>` +
      `　·　<span class="muted">成交理由公開可見</span>`;
    const posRows = (v.positions || []).map((x) => `<tr>
      <td class="l">${esc(x.symbol)}</td><td class="l">${esc(x.name)}</td>
      <td>${x.currency}</td><td>${fmt(x.qty, 0)}</td>
      <td>${fmtPx(x.avg_cost)}</td><td>${fmtPx(x.price)}</td>
      <td>${fmt(x.market_value)}</td>
      <td class="${cls(x.unrealized_pnl)}">${sign(x.unrealized_pnl)}${fmt(x.unrealized_pnl)} (${pct(x.unrealized_pnl_pct)})</td>
    </tr>`).join("");
    $("#uvPosTable").innerHTML =
      `<tr><th class="l">代號</th><th class="l">名稱</th><th>貨幣</th><th>數量</th><th>平均成本</th><th>現價</th><th>市值</th><th>未實現盈虧</th></tr>` +
      (posRows || `<tr><td colspan="8" class="empty">暫時未有持倉</td></tr>`);
    const tradeRows = (v.trades || []).map((tr) => `<tr>
      <td class="l">${tHK(tr.executed_at_iso)}</td>
      <td class="l">${esc(tr.symbol)}</td><td class="l">${esc(tr.name)}</td>
      <td><span class="pill ${tr.side}">${SIDE[tr.side] || tr.side}</span></td>
      <td>${fmt(tr.qty, 0)}</td><td>${fmtPx(tr.price)}</td>
      <td>${tr.currency} ${fmt(tr.amount)}</td>
      <td class="${cls(tr.realized_pnl)}">${tr.realized_pnl == null ? "-" : sign(tr.realized_pnl) + fmt(tr.realized_pnl)}</td>
      <td class="l reason-cell"><span class="reason-text">${tr.reason ? esc(tr.reason) : "—"}</span></td>
    </tr>`).join("");
    $("#uvTradeTable").innerHTML =
      `<tr><th class="l">成交時間 (HKT)</th><th class="l">代號</th><th class="l">名稱</th><th>方向</th><th>數量</th><th>成交價</th><th>金額</th><th>已實現盈虧</th><th class="l">理由</th></tr>` +
      (tradeRows || `<tr><td colspan="9" class="empty">暫時未有成交</td></tr>`);
  } catch (e) {
    $("#uvSummary").textContent = "❌ " + e.message;
  }
}

// ---------------------------------------------------------------- tabs / wiring
function showTab(name) {
  document.body.classList.toggle("learn-wide-mode", name === "learn");
  if (name !== "learn") document.body.classList.remove("learn-show-ai");
  $$(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === name));
  $("#tab-trade").classList.toggle("hidden", name !== "trade");
  const learn = $("#tab-learn");
  if (learn) learn.classList.toggle("hidden", name !== "learn");
  $("#tab-leaderboard").classList.toggle("hidden", name !== "leaderboard");
  if (name === "leaderboard") loadLeaderboard();
  else if (name === "learn" && typeof loadLearnTab === "function") loadLearnTab();
  else drawChart();
}
function route() {
  const h = location.hash;
  if (h === "#leaderboard" || location.pathname === "/leaderboard") showTab("leaderboard");
  else if (h === "#learn" || location.pathname === "/learn") showTab("learn");
  else showTab("trade");
}
function seg(id, key, after) {
  $(id).addEventListener("click", (e) => {
    const b = e.target.closest("button"); if (!b) return;
    $$(`${id} button`).forEach((x) => x.classList.toggle("on", x === b)); state[key] = b.dataset.v; after && after();
  });
}
function refreshAll() { refreshAccount(); loadSymbol(state.symbol); loadIndices(); }

// ---------------------------------------------------------------- US Indices (S&P 500 + NASDAQ)
async function loadIndices() {
  const bar = $("#indexBar");
  if (!bar) return;
  try {
    const data = await api("/api/indices");
    const list = data.indices || [];
    if (!list.length) return;
    bar.innerHTML = list.map((idx) => {
      const c = cls(idx.change);
      const srcTag = idx.source === "yahoo" ? "Yahoo 實時" : "模擬指數";
      return `<div class="index-card">
        <div>
          <div class="idx-title">${esc(idx.name_zh)} <span class="muted">(${esc(idx.name_en)})</span></div>
          <div class="idx-sub">${esc(idx.symbol)} · ${srcTag}</div>
        </div>
        <div class="idx-nums">
          <span class="idx-px ${c}">${fmt(idx.price, 2)}</span>
          <span class="idx-chg ${c}">${sign(idx.change)}${fmt(idx.change, 2)} (${pct(idx.change_pct)})</span>
        </div>
      </div>`;
    }).join("");
    syncFullscreenIndices(list);
  } catch {}
}

function syncFullscreenIndices(list) {
  const hud = $("#fsIndexHud");
  if (!hud || !list || !list.length) return;
  const eqHtml = state.portfolio && state.portfolio.total
    ? `<div class="ai-fs-pill" id="fsEquityPill"><span class="muted">總資產</span><strong>USD ${fmt(state.portfolio.total.equity)}</strong><span class="${cls(state.portfolio.total.return_pct)}">${pct(state.portfolio.total.return_pct)}</span></div>`
    : `<div class="ai-fs-pill" id="fsEquityPill"><span class="muted">總資產</span><strong>USD 1,000,000.00</strong></div>`;
  hud.innerHTML = list.map((idx) => {
    const c = cls(idx.change);
    return `<div class="ai-fs-pill"><span class="muted">${esc(idx.name_zh)}</span><strong class="${c}">${fmt(idx.price, 2)}</strong><span class="${c}">${pct(idx.change_pct)}</span></div>`;
  }).join("") + eqHtml;
}

function syncFullscreenPortfolio(p) {
  if (!p || !p.total) return;
  const eqPill = $("#fsEquityPill");
  if (eqPill) {
    eqPill.innerHTML = `<span class="muted">總資產</span><strong>USD ${fmt(p.total.equity)}</strong><span class="${cls(p.total.return_pct)}">${pct(p.total.return_pct)}</span>`;
  }
  const retTag = $("#fsReturnTag");
  if (retTag) {
    retTag.className = cls(p.total.return_pct);
    retTag.textContent = `回報 ${pct(p.total.return_pct)}`;
  }
  const listEl = $("#fsHoldingsList");
  if (listEl) {
    const pos = p.positions || [];
    listEl.innerHTML = pos.length
      ? pos.map((x) => `<div class="ai-fs-pos-row">
          <div><b>${esc(x.symbol)}</b> <span class="muted">${fmt(x.qty, 0)} 股</span></div>
          <div style="text-align:right"><div>$${fmt(x.market_value)}</div><div class="${cls(x.unrealized_pnl)}" style="font-size:11px">${sign(x.unrealized_pnl)}${fmt(x.unrealized_pnl)} (${pct(x.unrealized_pnl_pct)})</div></div>
        </div>`).join("")
      : `<div class="muted" style="font-size:12px">暫無持倉，用語音說「買入 10 股 AAPL」試試！</div>`;
  }
}

// ---------------------------------------------------------------- Synchronized AI Companion (Static -> Lip-Sync + Fullscreen)
let aiCompanionOn = localStorage.getItem("simAiOpen") !== "0";
let aiFullscreenOn = false;
let tradeAiCtrl = null;

function applyAiCompanionUi() {
  const shell = $("#workspaceShell");
  const side = $("#aiSidebar");
  const btn = $("#aiToggleBtn");
  if (!shell || !side || !btn) return;
  shell.classList.toggle("with-ai", aiCompanionOn);
  side.classList.toggle("hidden", !aiCompanionOn);
  btn.classList.toggle("on", aiCompanionOn);
  btn.textContent = aiCompanionOn ? "🎙️ AI 互動：開" : "🎙️ AI 互動：關";
  setTimeout(() => drawChart(), 50);
}

function setAiFullscreen(open) {
  aiFullscreenOn = open;
  const overlay = $("#aiFullscreenOverlay");
  if (!overlay) return;
  overlay.classList.toggle("hidden", !open);
  document.body.style.overflow = open ? "hidden" : "";
  if (open && state.portfolio) {
    syncFullscreenPortfolio(state.portfolio);
    loadIndices();
  }
}

let tradeAiHistory = [];

function renderTradeAiSuggestions(suggestions) {
  const list = Array.isArray(suggestions) ? suggestions.filter(Boolean).slice(0, 3) : [];
  ["#tradeQuickChips", "#fsQuickChips"].forEach((sel) => {
    const wrap = $(sel);
    if (!wrap) return;
    wrap.innerHTML = "";
    wrap.classList.toggle("hidden", list.length === 0);
    list.forEach((txt) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "chip";
      btn.textContent = txt;
      btn.addEventListener("click", () => sendTradeAiMessage(txt));
      wrap.appendChild(btn);
    });
  });
}

function renderComicBriefPreview() {
  const box = $("#comicBriefPreview");
  if (!box) return;
  box.classList.add("hidden");
  box.innerHTML = "";
}
window.renderComicBriefPreview = renderComicBriefPreview;

async function refreshComicBriefBanner() {
  try {
    const d = await api("/api/me/ai-generator-brief");
    renderComicBriefPreview(d && d.brief);
    return d && d.brief;
  } catch {
    renderComicBriefPreview(null);
    return null;
  }
}

async function sendTradeAiMessage(text) {
  if (!tradeAiCtrl) return;
  tradeAiCtrl.appendMessage("user", text);
  tradeAiCtrl.setThinkingCue();
  renderTradeAiSuggestions([]);
  const histToSend = tradeAiHistory.slice(-6);
  tradeAiHistory.push({role: "user", text});
  try {
    const res = await api("/api/ai/chat", {method: "POST", body: {message: text, history: histToSend}});
    const reply = res.reply || "已處理您的請求。";
    tradeAiHistory.push({role: "assistant", text: reply});
    if (tradeAiHistory.length > 12) tradeAiHistory = tradeAiHistory.slice(-12);
    tradeAiCtrl.appendMessage("assistant", reply, !!res.is_risk_warning);
    renderTradeAiSuggestions(res.suggestions);
    if (res.portfolio_updated) {
      refreshAccount();
      loadIndices();
      if ($("#tab-learn") && !$("#tab-learn").classList.contains("hidden") && typeof loadLearnTab === "function") {
        loadLearnTab();
      }
    }
    if (res.generator_brief) {
      renderComicBriefPreview(res.generator_brief);
      if (typeof window.onGeneratorBriefUpdated === "function") {
        window.onGeneratorBriefUpdated(res.generator_brief, !!res.lesson_triggered);
      }
    }
    if (res.avatar_url) {
      tradeAiCtrl.setAvatarUrl(res.avatar_url, res.avatar_label, res.avatar_gender);
      tradeAiCtrl.speak(reply, res.is_risk_warning ? "warning" : "speaking");
    } else if (Array.isArray(res.beats) && res.beats.length > 0) {
      tradeAiCtrl.playComicBeats(res.beats, !!res.is_risk_warning);
    } else {
      if (res.scene_prompt) tradeAiCtrl.applyDynamicScene(res.scene_prompt);
      tradeAiCtrl.speak(reply, res.is_risk_warning ? "warning" : "speaking");
    }
  } catch (err) {
    tradeAiCtrl.setAction("warning");
    tradeAiCtrl.appendMessage("assistant", "❌ " + err.message, true);
  }
}

function wireAiCompanion() {
  const btn = $("#aiToggleBtn");
  if (!btn || typeof window.createAiAdvisorController !== "function") return;
  tradeAiCtrl = window.createAiAdvisorController({
    stageEls: [$("#tradeAvatarStage"), $("#fsAvatarStage")],
    badgeEls: [$("#tradeAiBadge"), $("#fsAiBadge")],
    chatEl: $("#tradeAiChat"),
    subtitleEl: $("#fsSubtitle"),
    formEls: [$("#tradeAiForm"), $("#fsAiForm")],
    inputEls: [$("#tradeAiInput"), $("#fsAiInput")],
    micBtnEls: [$("#tradeAiMic"), $("#fsMicBtn")],
    muteBtnEls: [$("#tradeAiMute"), $("#fsMuteBtn")],
    stopBtnEls: [$("#tradeStopSpeakBtn"), $("#fsStopSpeakBtn")],
    confirmWrapEls: [$("#tradeVoiceConfirm"), $("#fsVoiceConfirm")],
    confirmTextEls: [$("#tradeVoiceConfirmText"), $("#fsVoiceConfirmText")],
    confirmSendEls: [$("#tradeVoiceSend"), $("#fsVoiceSend")],
    confirmRetryEls: [$("#tradeVoiceRetry"), $("#fsVoiceRetry")],
    confirmCancelEls: [$("#tradeVoiceCancel"), $("#fsVoiceCancel")],
    defaultMuted: false,
    onSend: sendTradeAiMessage,
  });
  window.getTradeAiCtrl = () => tradeAiCtrl;
  tradeAiCtrl.appendMessage("assistant", "嗨！我是 Evelyn，今天想先看哪只美股，还是聊聊你的持仓？");

  async function syncSavedAiHistoryToSidebar() {
    try {
      const d = await api("/api/me/ai-history?limit=40");
      const msgs = d.messages || [];
      tradeAiHistory = msgs.slice(-12).map((m) => ({role: m.role, text: m.text}));
      tradeAiCtrl.clearMessages();
      tradeAiCtrl.appendMessage("assistant", "嗨！我是 Evelyn，今天想先看哪只美股，还是聊聊你的持仓？");
      msgs.forEach((m) => tradeAiCtrl.appendMessage(m.role, m.text, !!m.is_risk_warning));
    } catch {}
  }
  syncSavedAiHistoryToSidebar();
  fetch("/api/ai/status").then((r) => r.json()).then((st) => {
    const el = $("#aiModeStatus");
    if (el && st && st.label) {
      el.textContent = st.label;
      el.style.color = st.connected ? "var(--up)" : "var(--warn)";
    }
  }).catch(() => {});
  btn.addEventListener("click", () => {
    if (document.body.classList.contains("learn-wide-mode")) {
      const shown = document.body.classList.toggle("learn-show-ai");
      if (shown) {
        aiCompanionOn = true;
        localStorage.setItem("simAiOpen", "1");
        applyAiCompanionUi();
      } else if (tradeAiCtrl) {
        tradeAiCtrl.stopSpeak();
      }
      return;
    }
    aiCompanionOn = !aiCompanionOn;
    localStorage.setItem("simAiOpen", aiCompanionOn ? "1" : "0");
    if (!aiCompanionOn && tradeAiCtrl) tradeAiCtrl.stopSpeak();
    applyAiCompanionUi();
  });
  window.openAdvisorForTextbook = (promptMsg) => {
    aiCompanionOn = true;
    localStorage.setItem("simAiOpen", "1");
    if (document.body.classList.contains("learn-wide-mode")) {
      document.body.classList.add("learn-show-ai");
    }
    applyAiCompanionUi();
    if (promptMsg) {
      sendTradeAiMessage(promptMsg);
    } else if ($("#tradeAiInput")) {
      $("#tradeAiInput").focus();
    }
  };
  if ($("#aiFsTopBtn")) $("#aiFsTopBtn").addEventListener("click", () => setAiFullscreen(!aiFullscreenOn));
  if ($("#tradeAiFsBtn")) $("#tradeAiFsBtn").addEventListener("click", () => setAiFullscreen(true));
  if ($("#fsExitBtn")) $("#fsExitBtn").addEventListener("click", () => setAiFullscreen(false));

  function curArtStyle() {
    return "";
  }

  async function swapTradeComicAvatar() {
    const btns = [$("#tradeSwapAvatarBtn"), $("#fsSwapAvatarBtn")].filter(Boolean);
    btns.forEach((b) => { b.disabled = true; });
    try {
      const d = await api("/api/ai/avatar/generate", {
        method: "POST",
        body: {
          style_prompt: "",
          exclude_url: tradeAiCtrl.getAvatarUrl(),
          character: tradeAiCtrl.getCharacter(),
          art_style: curArtStyle(),
        },
      });
      if (d && d.avatar_url) tradeAiCtrl.setAvatarUrl(d.avatar_url, d.style_label, d.gender);
    } catch {}
    finally { btns.forEach((b) => { b.disabled = false; }); }
  }
  if ($("#tradeSwapAvatarBtn")) $("#tradeSwapAvatarBtn").addEventListener("click", swapTradeComicAvatar);
  if ($("#fsSwapAvatarBtn")) $("#fsSwapAvatarBtn").addEventListener("click", swapTradeComicAvatar);

  // ---- custom character modal
  (function initCharacterModal() {
    const modal = $("#characterModal");
    if (!modal) return;
    const descEl = $("#characterDesc");
    const statusEl = $("#characterStatus");
    const btnIds = ["#characterApplyBtn", "#characterRandomBtn", "#characterResetBtn"];
    function setBusy(busy, msg) {
      btnIds.forEach((id) => { if ($(id)) $(id).disabled = busy; });
      statusEl.textContent = msg || "";
    }
    function open() {
      descEl.value = tradeAiCtrl.getCharacter() || "";
      setBusy(false, "");
      modal.classList.remove("hidden");
      descEl.focus();
    }
    function close() { modal.classList.add("hidden"); }
    async function generate(mode) {
      const text = descEl.value.trim();
      const style = curArtStyle();
      let body;
      if (mode === "reset") {
        tradeAiCtrl.setCharacter("");
        body = {style_prompt: "", exclude_url: tradeAiCtrl.getAvatarUrl(), art_style: style};
      } else if (mode === "random" || !text) {
        body = {style_prompt: "", exclude_url: tradeAiCtrl.getAvatarUrl(), random_character: true, art_style: style};
      } else {
        body = {style_prompt: "", exclude_url: tradeAiCtrl.getAvatarUrl(), character: text, art_style: style};
      }
      setBusy(true, "角色生成中，約 3 秒…");
      try {
        const d = await api("/api/ai/avatar/generate", {method: "POST", body});
        if (d && d.avatar_url) {
          if (mode !== "reset") tradeAiCtrl.setCharacter(d.character || text);
          tradeAiCtrl.setAvatarUrl(d.avatar_url, d.style_label, d.gender);
          close();
        } else {
          setBusy(false, "生成失敗，請再試一次");
        }
      } catch {
        setBusy(false, "生成失敗，請再試一次");
      }
    }
    ["#tradeCharBtn", "#fsCharBtn"].forEach((id) => { if ($(id)) $(id).addEventListener("click", open); });
    $("#characterCancelBtn").addEventListener("click", close);
    $("#characterApplyBtn").addEventListener("click", () => generate("apply"));
    $("#characterRandomBtn").addEventListener("click", () => generate("random"));
    $("#characterResetBtn").addEventListener("click", () => generate("reset"));
    modal.addEventListener("click", (e) => { if (e.target === modal) close(); });
  })();

  const comicBook = {comicId: null, panels: [], index: 0, loadingMap: {}, artStyle: ""};

  function ensureComicPageImage(idx) {
    const p = comicBook.panels[idx];
    if (!p || p.image_url || comicBook.loadingMap[idx]) return;
    comicBook.loadingMap[idx] = true;
    api("/api/ai/comic-page", {
      method: "POST",
      body: {
        visual_prompt: p.visual_prompt || p.caption || "",
        page_num: idx + 1,
        scene_mode: "story",
        record_kind: comicBook.comicId ? "comic" : "",
        record_id: comicBook.comicId,
        page_index: idx,
        art_style: comicBook.artStyle || curArtStyle(),
      },
    })
      .then((res) => {
        if (res && res.image_url) {
          p.image_url = res.image_url;
          if (comicBook.index === idx) renderComicBookPage(idx, null);
        }
      })
      .catch(() => {})
      .finally(() => { comicBook.loadingMap[idx] = false; });
  }

  function renderComicBookPage(idx, flipDir) {
    const body = $("#comicStripBody");
    const nav = $("#comicNavBar");
    const counter = $("#comicPageCounter");
    const dots = $("#comicPageDots");
    const prevBtn = $("#comicPrevBtn");
    const nextBtn = $("#comicNextBtn");
    if (!body || !comicBook.panels.length) return;
    const total = comicBook.panels.length;
    comicBook.index = Math.max(0, Math.min(total - 1, idx));
    const p = comicBook.panels[comicBook.index];

    // Load current page if pending + silently pre-render next page for instant turn
    ensureComicPageImage(comicBook.index);
    if (comicBook.index + 1 < total) ensureComicPageImage(comicBook.index + 1);

    body.classList.remove("flip-next", "flip-prev");
    if (flipDir === "next" || flipDir === "prev") {
      void body.offsetWidth;
      body.classList.add(flipDir === "next" ? "flip-next" : "flip-prev");
    }

    const styleLabel = (comicBook.artStyle || curArtStyle()) || "新海誠（預設）";
    const imgHtml = p.image_url
      ? `<img src="${p.image_url}" alt="">`
      : `<div class="comic-page-loading">🎨 正在以「${esc(styleLabel)}」繪製第 ${comicBook.index + 1} 頁漫畫…</div>`;
    const chapterTitle = (window.SimComicBubbles ? window.SimComicBubbles.cleanLocation(p.title) : p.title) || (`第 ${comicBook.index + 1} 頁`);
    body.innerHTML =
      `<div class="manga-chapter-bar">` +
        `<span>📖 第 ${comicBook.index + 1} / ${total} 頁 · ${esc(p.title || chapterTitle)}</span>` +
        `<span class="muted" style="font-size:11px;font-weight:500">🖐️ 對話泡泡可拖動調整位置</span>` +
      `</div>` +
      `<div class="comic-book-img-wrap">${imgHtml}</div>` +
      `<div class="comic-book-cap"></div>`;
    const imgWrap = body.querySelector(".comic-book-img-wrap");
    if (window.SimComicBubbles && imgWrap) {
      window.SimComicBubbles.mountBubbles(imgWrap, p);
    }
    body.querySelector(".comic-book-cap").textContent = p.caption || "";

    if (nav) nav.classList.remove("hidden");
    if (counter) counter.textContent = `第 ${comicBook.index + 1} / ${total} 頁`;
    if (prevBtn) prevBtn.disabled = comicBook.index === 0;
    if (nextBtn) {
      nextBtn.disabled = comicBook.index === total - 1;
      nextBtn.textContent = comicBook.index === total - 1 ? "已到最後一頁 ✓" : "下一頁 ▶";
    }
    if (dots) {
      dots.innerHTML = comicBook.panels.map((_, i) =>
        `<button type="button" class="comic-dot${i === comicBook.index ? " on" : ""}" data-page="${i}" aria-label="第 ${i + 1} 頁"></button>`
      ).join("");
    }
  }

  function openSavedComicInModal(data) {
    const modal = $("#comicStripModal");
    const nav = $("#comicNavBar");
    const titleEl = $("#comicStripTitle");
    const lessonEl = $("#comicStripLesson");
    if (!modal || !data) return;
    modal.classList.remove("hidden");
    if (typeof window.syncSimArtStyleUi === "function") window.syncSimArtStyleUi();
    refreshComicBriefBanner();
    comicBook.comicId = data.id || data.comic_id || null;
    comicBook.artStyle = data.art_style || "";
    comicBook.panels = data.panels || [];
    comicBook.index = 0;
    comicBook.loadingMap = {};
    titleEl.textContent = `📖 ${data.title || "我的投資實戰課堂漫畫"}（共 ${comicBook.panels.length} 頁）`;
    lessonEl.textContent = "💡 核心財商重點：" + (data.lesson || "");
    if (nav) nav.classList.toggle("hidden", !comicBook.panels.length);
    renderComicBookPage(0, null);
  }

  async function openEducationalComicStrip() {
    const modal = $("#comicStripModal");
    const body = $("#comicStripBody");
    const nav = $("#comicNavBar");
    const titleEl = $("#comicStripTitle");
    const lessonEl = $("#comicStripLesson");
    if (!modal || !body) return;
    modal.classList.remove("hidden");
    if (typeof window.syncSimArtStyleUi === "function") window.syncSimArtStyleUi();
    refreshComicBriefBanner();
    if (nav) nav.classList.add("hidden");
    const chosenStyle = curArtStyle();
    const styleName = chosenStyle || "新海誠（預設）";
    comicBook.comicId = null;
    comicBook.artStyle = chosenStyle;
    comicBook.panels = [];
    comicBook.index = 0;
    comicBook.loadingMap = {};
    titleEl.textContent = `🎨 正在以「${styleName}」創作投資故事漫畫…`;
    lessonEl.textContent = "AI 正在讀取你最近 10 次對話內容（不包含更早紀錄），隨機構思劇情結構與分鏡（約 4–6 秒）";
    body.innerHTML = `<div class="comic-page-loading" style="min-height:320px">⏳ AI 編劇隨機策劃劇情結構、場景動作與 ${esc(styleName)} 分鏡中…</div>`;
    try {
      const data = await api("/api/ai/comic-strip", {
        method: "POST",
        body: {gender: "female", art_style: chosenStyle},
      });
      comicBook.comicId = data.comic_id || null;
      comicBook.artStyle = data.art_style != null ? data.art_style : chosenStyle;
      comicBook.panels = data.panels || [];
      titleEl.textContent = `📖 ${data.title || "我的投資實戰課堂漫畫"}（共 ${comicBook.panels.length} 頁）`;
      lessonEl.textContent = "💡 核心財商重點：" + (data.lesson || "");
      renderComicBookPage(0, null);
    } catch (err) {
      body.innerHTML = `<div class="msg err" style="padding:24px">❌ 生成失敗：${err.message}</div>`;
    }
  }

  function closeComicStripModal() {
    if (tradeAiCtrl) tradeAiCtrl.stopSpeak();
    $("#comicStripModal").classList.add("hidden");
  }

  if ($("#tradeComicStripBtn")) $("#tradeComicStripBtn").addEventListener("click", openEducationalComicStrip);
  if ($("#fsComicStripBtn")) $("#fsComicStripBtn").addEventListener("click", openEducationalComicStrip);
  if ($("#comicRegenBtn")) $("#comicRegenBtn").addEventListener("click", () => {
    if (tradeAiCtrl) tradeAiCtrl.stopSpeak();
    openEducationalComicStrip();
  });
  if ($("#comicCloseBtn")) $("#comicCloseBtn").addEventListener("click", closeComicStripModal);
  if ($("#comicPrevBtn")) $("#comicPrevBtn").addEventListener("click", () => {
    if (comicBook.index > 0) {
      if (tradeAiCtrl) tradeAiCtrl.stopSpeak();
      renderComicBookPage(comicBook.index - 1, "prev");
    }
  });
  if ($("#comicNextBtn")) $("#comicNextBtn").addEventListener("click", () => {
    if (comicBook.index + 1 < comicBook.panels.length) {
      if (tradeAiCtrl) tradeAiCtrl.stopSpeak();
      renderComicBookPage(comicBook.index + 1, "next");
    }
  });
  if ($("#comicPageDots")) $("#comicPageDots").addEventListener("click", (e) => {
    const d = e.target.closest("[data-page]");
    if (!d) return;
    const target = Number(d.dataset.page);
    if (!isNaN(target) && target !== comicBook.index) {
      if (tradeAiCtrl) tradeAiCtrl.stopSpeak();
      renderComicBookPage(target, target > comicBook.index ? "next" : "prev");
    }
  });
  if ($("#comicReadBtn")) {
    const readBtn = $("#comicReadBtn");
    tradeAiCtrl.onSpeakingChange((speaking) => {
      readBtn.textContent = speaking ? "⏹️ 停止朗讀" : "🔊 朗讀本頁";
      readBtn.classList.toggle("stop-voice", speaking);
      readBtn.classList.toggle("ghost", !speaking);
    });
    readBtn.addEventListener("click", () => {
      if (!tradeAiCtrl) return;
      if (tradeAiCtrl.isSpeaking()) {
        tradeAiCtrl.stopSpeak();
        return;
      }
      const p = comicBook.panels[comicBook.index];
      if (p) {
        const spoken = (window.SimComicBubbles
          ? window.SimComicBubbles.extractBubbles(p).map((b) => b.text).join("。")
          : (p.dialogue || "")).trim();
        tradeAiCtrl.speak(spoken || (p.caption || "").trim(), "speaking");
      }
    });
  }
  document.addEventListener("keydown", (e) => {
    const modal = $("#comicStripModal");
    if (!modal || modal.classList.contains("hidden")) return;
    if (e.key === "ArrowRight" && comicBook.index + 1 < comicBook.panels.length) {
      if (tradeAiCtrl) tradeAiCtrl.stopSpeak();
      renderComicBookPage(comicBook.index + 1, "next");
    } else if (e.key === "ArrowLeft" && comicBook.index > 0) {
      if (tradeAiCtrl) tradeAiCtrl.stopSpeak();
      renderComicBookPage(comicBook.index - 1, "prev");
    } else if (e.key === "Escape") {
      closeComicStripModal();
    }
  });

  // ---- Unified Creation Library Modal (投資漫畫 + AI 漫畫教材歷史記錄) ----
  let libData = {items: [], counts: {all: 0, comic: 0, lesson: 0}};
  let libFilter = "all";

  function renderAiLibrary() {
    const listEl = $("#aiLibraryList");
    if (!listEl) return;
    const c = libData.counts || {all: 0, comic: 0, lesson: 0};
    $$("#libFilterTabs button").forEach((b) => {
      const k = b.dataset.libFilter;
      b.classList.toggle("on", k === libFilter);
      if (k === "all") b.textContent = `全部 (${c.all || 0})`;
      else if (k === "comic") b.textContent = `📖 投資漫畫 (${c.comic || 0})`;
      else if (k === "lesson") b.textContent = `🎓 AI 漫畫教材 (${c.lesson || 0})`;
    });
    const rows = (libData.items || []).filter((it) => libFilter === "all" || it.kind === libFilter);
    if (!rows.length) {
      listEl.innerHTML = `<div class="muted" style="text-align:center;padding:36px 12px">暫無生成記錄，試試在對話欄點擊「📖 投資漫畫」開始創作吧！</div>`;
      return;
    }
    listEl.innerHTML = rows.map((it) => {
      const isLesson = it.kind === "lesson";
      const kindBadge = isLesson
        ? `<span class="badge" style="background:rgba(59,130,246,.2);color:#93c5fd">🎓 AI 漫畫教材 · Lv.${esc(String(it.level || 1))} ${esc(it.level_name || "")}</span>`
        : `<span class="badge" style="background:rgba(250,204,21,.16);color:#fde047">📖 投資漫畫</span>`;
      const curTag = it.is_current_lesson ? `<span class="badge" style="background:rgba(34,197,94,.2);color:#86efac">最新</span>` : "";
      const pagesTag = `<span class="muted" style="font-size:11px">共 ${esc(String(it.page_count || 1))} 頁 · ${esc(fmtHistTime(it.created_at))}</span>`;
      return (
        `<div class="lib-card" data-lkind="${esc(it.kind)}" data-lid="${it.id}">` +
          `<img class="lib-thumb" src="${esc(it.cover_url || "/static/images/advisor/shinkai_base.png")}" alt="">` +
          `<div class="lib-body">` +
            `<div class="lib-badges">${kindBadge}${curTag}${pagesTag}</div>` +
            `<div class="lib-title">${esc(it.title || "")}</div>` +
            (it.subtitle ? `<div class="lib-sub muted">${esc(it.subtitle)}</div>` : "") +
          `</div>` +
          `<div class="lib-actions">` +
            `<button type="button" class="btn primary small" data-lib-open="${esc(it.kind)}:${it.id}">📖 打開閱讀</button>` +
            `<button type="button" class="btn ghost small" data-lib-del="${esc(it.kind)}:${it.id}">🗑️ 刪除</button>` +
          `</div>` +
        `</div>`
      );
    }).join("");
  }

  async function openAiLibraryModal(initialFilter) {
    const modal = $("#aiLibraryModal");
    const listEl = $("#aiLibraryList");
    if (!modal || !listEl) return;
    if (initialFilter === "comic" || initialFilter === "lesson" || initialFilter === "all") {
      libFilter = initialFilter;
    }
    modal.classList.remove("hidden");
    listEl.innerHTML = `<div class="muted" style="text-align:center;padding:32px">載入生成記錄中…</div>`;
    try {
      libData = await api("/api/me/ai-library?limit=60");
      renderAiLibrary();
    } catch (err) {
      listEl.innerHTML = `<div class="msg err" style="padding:16px">❌ ${esc(err.message)}</div>`;
    }
  }
  window.openAiLibraryModal = openAiLibraryModal;

  ["#tradeLibraryBtn", "#fsLibraryBtn", "#comicLibraryBtn"].forEach((id) => {
    if ($(id)) $(id).addEventListener("click", () => openAiLibraryModal(id === "#comicLibraryBtn" ? "comic" : "all"));
  });
  if ($("#libCloseBtn")) $("#libCloseBtn").addEventListener("click", () => $("#aiLibraryModal").classList.add("hidden"));
  if ($("#aiLibraryModal")) {
    $("#aiLibraryModal").addEventListener("click", (e) => {
      if (e.target === $("#aiLibraryModal")) $("#aiLibraryModal").classList.add("hidden");
    });
  }
  if ($("#libFilterTabs")) {
    $("#libFilterTabs").addEventListener("click", (e) => {
      const b = e.target.closest("[data-lib-filter]");
      if (!b) return;
      libFilter = b.dataset.libFilter || "all";
      renderAiLibrary();
    });
  }
  if ($("#aiLibraryList")) {
    $("#aiLibraryList").addEventListener("click", async (e) => {
      const openBtn = e.target.closest("[data-lib-open]");
      if (openBtn) {
        const [kind, rawId] = openBtn.dataset.libOpen.split(":");
        openBtn.disabled = true;
        try {
          const item = await api(`/api/me/ai-library/${encodeURIComponent(kind)}/${Number(rawId)}`);
          $("#aiLibraryModal").classList.add("hidden");
          if (kind === "comic") {
            openSavedComicInModal(item);
          } else {
            if ($("#comicStripModal")) $("#comicStripModal").classList.add("hidden");
            if (aiFullscreenOn) setAiFullscreen(false);
            window._pendingSavedLesson = item;
            if (location.hash !== "#learn") {
              location.hash = "#learn";
            } else if (typeof window.openSavedAiLesson === "function") {
              window._pendingSavedLesson = null;
              window.openSavedAiLesson(item);
            }
          }
        } catch (err) {
          toast(err.message || "打開失敗");
        } finally {
          openBtn.disabled = false;
        }
        return;
      }
      const delBtn = e.target.closest("[data-lib-del]");
      if (delBtn) {
        const [kind, rawId] = delBtn.dataset.libDel.split(":");
        const itemId = Number(rawId);
        delBtn.disabled = true;
        try {
          await api(`/api/me/ai-library/${encodeURIComponent(kind)}/${itemId}`, {method: "DELETE"});
          libData.items = (libData.items || []).filter((x) => !(x.kind === kind && x.id === itemId));
          libData.counts = {
            all: libData.items.length,
            comic: libData.items.filter((x) => x.kind === "comic").length,
            lesson: libData.items.filter((x) => x.kind === "lesson").length,
          };
          renderAiLibrary();
          if (typeof window.onAiLibraryDeleted === "function") window.onAiLibraryDeleted(kind, itemId);
        } catch (err) {
          toast(err.message || "刪除失敗");
          delBtn.disabled = false;
        }
      }
    });
  }

  // ---- AI Conversation History Viewer & Selective Deletion Modal ----
  let loadedHistoryRows = [];
  const selectedHistIds = new Set();

  function updateHistSelBtn() {
    const btn = $("#histDeleteSelBtn");
    if (!btn) return;
    btn.disabled = selectedHistIds.size === 0;
    btn.textContent = `🗑️ 刪除所選 (${selectedHistIds.size})`;
  }

  function fmtHistTime(iso) {
    if (!iso) return "";
    try {
      const dt = new Date(iso);
      if (isNaN(dt.getTime())) return iso;
      return dt.toLocaleString("zh-HK", {month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit"});
    } catch { return iso; }
  }

  function renderAiHistoryList() {
    const listEl = $("#aiHistoryList");
    if (!listEl) return;
    updateHistSelBtn();
    if (!loadedHistoryRows.length) {
      listEl.innerHTML = `<div class="muted" style="text-align:center;padding:36px 12px">暫無歷史對話記錄</div>`;
      return;
    }
    listEl.innerHTML = loadedHistoryRows.map((m) => {
      const isUser = m.role === "user";
      const checked = selectedHistIds.has(m.id) ? "checked" : "";
      const who = isUser ? "👤 你" : "🎨 Evelyn";
      const tools = (m.tools_used && m.tools_used.length) ? ` · 工具: ${esc(m.tools_used.join(", "))}` : "";
      return (
        `<div class="hist-row ${isUser ? "user" : "assistant"}" data-hid="${m.id}">` +
          `<label class="hist-check"><input type="checkbox" data-hcheck="${m.id}" ${checked}></label>` +
          `<div class="hist-main">` +
            `<div class="hist-meta"><b>${who}</b><span class="muted">${esc(fmtHistTime(m.created_at))}${tools}</span></div>` +
            `<div class="hist-text">${esc(m.text || "")}</div>` +
          `</div>` +
          `<button type="button" class="btn ghost small hist-del-one" data-hdel="${m.id}" title="刪除此條">刪除</button>` +
        `</div>`
      );
    }).join("");
  }

  async function openAiHistoryModal() {
    const modal = $("#aiHistoryModal");
    const listEl = $("#aiHistoryList");
    if (!modal || !listEl) return;
    modal.classList.remove("hidden");
    selectedHistIds.clear();
    updateHistSelBtn();
    listEl.innerHTML = `<div class="muted" style="text-align:center;padding:32px">載入對話記錄中…</div>`;
    try {
      const d = await api("/api/me/ai-history?limit=150");
      loadedHistoryRows = d.messages || [];
      renderAiHistoryList();
    } catch (err) {
      listEl.innerHTML = `<div class="msg err" style="padding:16px">❌ ${esc(err.message)}</div>`;
    }
  }

  async function deleteHistoryIds(ids) {
    if (!ids.length) return;
    await api("/api/me/ai-history/delete", {method: "POST", body: {ids}});
    const rm = new Set(ids);
    loadedHistoryRows = loadedHistoryRows.filter((m) => !rm.has(m.id));
    ids.forEach((id) => selectedHistIds.delete(id));
    renderAiHistoryList();
    await syncSavedAiHistoryToSidebar();
  }

  if ($("#tradeHistoryBtn")) $("#tradeHistoryBtn").addEventListener("click", openAiHistoryModal);
  if ($("#fsHistoryBtn")) $("#fsHistoryBtn").addEventListener("click", openAiHistoryModal);
  if ($("#histCloseBtn")) $("#histCloseBtn").addEventListener("click", () => $("#aiHistoryModal").classList.add("hidden"));
  if ($("#aiHistoryList")) {
    $("#aiHistoryList").addEventListener("change", (e) => {
      const cb = e.target.closest("[data-hcheck]");
      if (!cb) return;
      const id = Number(cb.dataset.hcheck);
      if (cb.checked) selectedHistIds.add(id);
      else selectedHistIds.delete(id);
      updateHistSelBtn();
    });
    $("#aiHistoryList").addEventListener("click", async (e) => {
      const delBtn = e.target.closest("[data-hdel]");
      if (!delBtn) return;
      delBtn.disabled = true;
      try { await deleteHistoryIds([Number(delBtn.dataset.hdel)]); } catch {}
    });
  }
  if ($("#histDeleteSelBtn")) {
    $("#histDeleteSelBtn").addEventListener("click", async () => {
      const ids = Array.from(selectedHistIds);
      if (!ids.length) return;
      $("#histDeleteSelBtn").disabled = true;
      try { await deleteHistoryIds(ids); } catch {}
    });
  }
  if ($("#histClearAllBtn")) {
    $("#histClearAllBtn").addEventListener("click", async () => {
      if (!loadedHistoryRows.length) return;
      if (!confirm("確定要清空全部 AI 對話記錄嗎？")) return;
      try {
        await api("/api/me/ai-history", {method: "DELETE"});
        loadedHistoryRows = [];
        selectedHistIds.clear();
        renderAiHistoryList();
        await syncSavedAiHistoryToSidebar();
      } catch {}
    });
  }

  document.addEventListener("keydown", (e) => {
    const tag = (e.target && e.target.tagName) || "";
    if (e.key === "Escape" && aiFullscreenOn) {
      setAiFullscreen(false);
      return;
    }
    if ((e.key === "f" || e.key === "F") && !e.ctrlKey && !e.metaKey && !e.altKey && tag !== "INPUT" && tag !== "TEXTAREA") {
      e.preventDefault();
      setAiFullscreen(!aiFullscreenOn);
    }
  });

  $$("[data-trade-ai]").forEach((chip) => {
    chip.addEventListener("click", () => {
      if (!aiCompanionOn && !aiFullscreenOn) {
        aiCompanionOn = true;
        localStorage.setItem("simAiOpen", "1");
        applyAiCompanionUi();
      }
      sendTradeAiMessage(chip.getAttribute("data-trade-ai"));
    });
  });
  applyAiCompanionUi();
}

// ---------------------------------------------------------------- symbol autocomplete
let suggestTimer = null, suggestItems = [], suggestIdx = -1, suggestReq = 0;

function hideSuggest() {
  const box = $("#suggestBox"), inp = $("#symbolInput");
  if (!box) return;
  box.classList.add("hidden"); box.innerHTML = "";
  suggestItems = []; suggestIdx = -1;
  if (inp) inp.setAttribute("aria-expanded", "false");
}

function renderSuggest(items) {
  const box = $("#suggestBox"), inp = $("#symbolInput");
  suggestItems = items || []; suggestIdx = items.length ? 0 : -1;
  if (!items.length) { hideSuggest(); return; }
  box.innerHTML = items.map((it, i) => {
    const mkt = "美股";
    return `<li role="option" data-i="${i}" class="${i === 0 ? "active" : ""}">` +
      `<span><span class="s-sym">${esc(it.symbol)}</span> <span class="s-name">${esc(it.name)}</span></span>` +
      `<span class="s-mkt">${mkt}</span></li>`;
  }).join("");
  box.classList.remove("hidden");
  inp.setAttribute("aria-expanded", "true");
}

function highlightSuggest(i) {
  suggestIdx = i;
  $$("#suggestBox li").forEach((li, n) => li.classList.toggle("active", n === i));
  const active = $("#suggestBox li.active");
  if (active) active.scrollIntoView({block: "nearest"});
}

async function fetchSuggest(q) {
  const req = ++suggestReq;
  if (!q.trim()) { hideSuggest(); return; }
  try {
    const data = await api(`/api/symbols/suggest?q=${encodeURIComponent(q)}&limit=10`);
    if (req !== suggestReq) return;
    renderSuggest(data.results || []);
  } catch {
    if (req === suggestReq) hideSuggest();
  }
}

function pickSuggest(i) {
  const it = suggestItems[i];
  if (!it) return;
  $("#symbolInput").value = it.symbol;
  hideSuggest();
  loadSymbol(it.symbol);
}

function wireSuggest() {
  const inp = $("#symbolInput"), box = $("#suggestBox");
  if (!inp || !box) return;
  inp.addEventListener("input", () => {
    clearTimeout(suggestTimer);
    const q = inp.value;
    suggestTimer = setTimeout(() => fetchSuggest(q), 120);
  });
  inp.addEventListener("keydown", (e) => {
    if (box.classList.contains("hidden") || !suggestItems.length) {
      if (e.key === "Escape") hideSuggest();
      return;
    }
    if (e.key === "ArrowDown") {
      e.preventDefault();
      highlightSuggest(Math.min(suggestIdx + 1, suggestItems.length - 1));
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      highlightSuggest(Math.max(suggestIdx - 1, 0));
    } else if (e.key === "Enter" && suggestIdx >= 0) {
      e.preventDefault();
      pickSuggest(suggestIdx);
    } else if (e.key === "Escape") {
      e.preventDefault();
      hideSuggest();
    }
  });
  box.addEventListener("mousedown", (e) => {
    const li = e.target.closest("li"); if (!li) return;
    e.preventDefault();
    pickSuggest(Number(li.dataset.i));
  });
  inp.addEventListener("blur", () => setTimeout(hideSuggest, 150));
}


function fmtDollarVol(v) {
  if (v == null || !isFinite(v) || v <= 0) return "";
  if (v >= 1e9) return `$${(v / 1e9).toFixed(1)}B`;
  if (v >= 1e6) return `$${(v / 1e6).toFixed(0)}M`;
  return `$${Math.round(v).toLocaleString()}`;
}

const HOT_HINTS = {
  most_active: "數據即時讀取自 Yahoo Finance · Most Active（活躍≠推薦）",
  trending: "數據即時讀取自 Yahoo Finance · Trending Now 熱搜趨勢（活躍≠推薦）",
  turnover: "按美股即時成交額由大到小排序（活躍≠推薦）",
};

function renderQuickChips(items, tab) {
  const list = (items && items.length)
    ? items.map((x) => (typeof x === "string" ? {symbol: x, dollarVolume: null} : x))
    : QUICK.map((s) => ({symbol: s, dollarVolume: null}));
  const showVol = (tab || state.hotTab) === "turnover";
  $("#quickChips").innerHTML = list.map((x) => {
    let meta = "";
    if (showVol) {
      const dv = fmtDollarVol(x.dollarVolume);
      if (dv) meta = ` <small class="muted" style="font-weight:500">${dv}</small>`;
    } else if (x.changePct != null && isFinite(x.changePct)) {
      const cls = x.changePct >= 0 ? "up" : "down";
      meta = ` <small class="${cls}" style="font-weight:600">${x.changePct >= 0 ? "+" : ""}${Number(x.changePct).toFixed(1)}%</small>`;
    }
    const tip = x.name ? `${x.name}${x.price ? " $" + x.price : ""}` : x.symbol;
    return `<span class="chip" data-sym="${esc(x.symbol)}" title="${esc(tip)}">${esc(x.symbol)}${meta}</span>`;
  }).join("");
}

async function loadHotSymbols(tabOverride) {
  if (!state.user) return;
  const tab = tabOverride || state.hotTab || "most_active";
  state.hotTab = tab;
  $$("#hotTabs .hot-tab").forEach((b) => b.classList.toggle("on", b.dataset.hotTab === tab));
  if ($("#hotHint")) $("#hotHint").textContent = HOT_HINTS[tab] || HOT_HINTS.most_active;
  try {
    const data = await api(`/api/symbols/hot?tab=${encodeURIComponent(tab)}`);
    const items = (data.symbols || []).filter((x) => x && x.symbol);
    if (items.length) {
      state.hotSymbols = items;
      renderQuickChips(items, tab);
    } else if (!state.hotSymbols) {
      renderQuickChips(QUICK, tab);
    }
  } catch {
    if (!state.hotSymbols) renderQuickChips(QUICK, tab);
  }
}

function init() {
  renderQuickChips(QUICK);
  if ($("#hotTabs")) {
    $("#hotTabs").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-hot-tab]");
      if (btn) loadHotSymbols(btn.dataset.hotTab);
    });
  }
  $("#ranges").innerHTML = RANGES.map(([k, l]) => `<button data-r="${k}" class="${k === state.range ? "on" : ""}">${l}</button>`).join("");
  $("#ranges").addEventListener("click", (e) => { const b = e.target.closest("button"); if (!b) return;
    state.range = b.dataset.r; $$("#ranges button").forEach((x) => x.classList.toggle("on", x === b)); loadChart(); });
  wireSuggest();
  $("#searchForm").addEventListener("submit", (e) => {
    e.preventDefault(); hideSuggest();
    const v = $("#symbolInput").value.trim(); if (v) loadSymbol(v);
  });
  document.body.addEventListener("click", async (e) => {
    const t = e.target;
    const symEl = t.closest && t.closest("[data-sym]");
    if (symEl) { loadSymbol(symEl.dataset.sym); window.scrollTo({top: 0, behavior: "smooth"}); }
    if (t.dataset.sell) {
      await loadSymbol(t.dataset.sell); $("#sideSeg button[data-v=SELL]").click(); $("#oQty").value = t.dataset.qty; updateEstimate();
      window.scrollTo({top: 0, behavior: "smooth"});
    }
    if (t.dataset.cancel) {
      try { await api(`${U()}/orders/${t.dataset.cancel}/cancel`, {method: "POST"}); toast("已取消訂單"); refreshAccount(); }
      catch (err) { toast(err.message); }
    }
    const editBtn = t.closest("[data-edit-reason]");
    if (editBtn) {
      openEditReasonModal(
        editBtn.getAttribute("data-edit-reason"),
        Number(editBtn.getAttribute("data-edit-id")),
        editBtn.getAttribute("data-edit-current") || ""
      );
    }
  });
  seg("#sideSeg", "side", updateEstimate);
  // typeSeg: ignore MARKET clicks outside RTH
  $("#typeSeg").addEventListener("click", (e) => {
    const b = e.target.closest("button"); if (!b || b.disabled) return;
    if (b.dataset.v === "MARKET" && !marketAllows()) {
      applySessionUi();
      return;
    }
    $$("#typeSeg button").forEach((x) => x.classList.toggle("on", x === b));
    state.type = b.dataset.v;
    $("#limitRow").classList.toggle("hidden", state.type !== "LIMIT");
    if (state.type === "LIMIT" && state.quote) $("#oLimit").value = state.quote.price;
    updateEstimate();
  });
  seg("#histSeg", "hist", renderHistory);
  ["#oQty", "#oLimit"].forEach((s) => $(s).addEventListener("input", updateEstimate));
  $("#qtyPlus").onclick = () => { $("#oQty").value = (Number($("#oQty").value) || 0) + lot(); updateEstimate(); };
  $("#qtyMinus").onclick = () => { $("#oQty").value = Math.max(lot(), (Number($("#oQty").value) || 0) - lot()); updateEstimate(); };
  $("#orderForm").addEventListener("submit", submitOrder);
  if ($("#reasonCancel")) $("#reasonCancel").onclick = () => openReasonModal(false);
  if ($("#reasonSkip")) $("#reasonSkip").onclick = () => {
    if (reasonEditTarget) return;
    const ta = $("#reasonText");
    if (ta) ta.value = "";
    confirmReasonOrder();
  };
  if ($("#reasonForm")) $("#reasonForm").addEventListener("submit", confirmReasonOrder);
  const reasonModal = $("#reasonModal");
  if (reasonModal) reasonModal.addEventListener("click", (e) => { if (e.target === reasonModal) openReasonModal(false); });
  $("#logoutBtn").onclick = logout;
  $("#changePwBtn").onclick = () => openPw(true);
  $("#pwCancel").onclick = () => openPw(false);
  $("#pwForm").addEventListener("submit", changePw);
  $("#changeEmailBtn").onclick = () => openEmail(true);
  $("#emCancel").onclick = () => openEmail(false);

function openNameModal(show) {
  const m = $("#nameModal");
  if (!m) return;
  m.classList.toggle("hidden", !show);
  if (show) {
    $("#nameForm").reset();
    $("#nmMsg").textContent = "";
    $("#nmUser").value = state.user || "";
    $("#nmUser").focus();
  }
}
async function changeUsername(e) {
  e.preventDefault();
  const msg = $("#nmMsg");
  msg.className = "msg"; msg.textContent = "";
  const name = ($("#nmUser").value || "").trim();
  try {
    const r = await api("/api/auth/change-username", {method: "POST", body: {username: name}});
    state.user = r.username;
    $("#userName").textContent = r.username;
    openNameModal(false);
    toast("用戶名已更改為 " + r.username);
    if (!$("#tab-leaderboard").classList.contains("hidden")) loadLeaderboard();
  } catch (err) {
    msg.className = "msg err";
    msg.textContent = "❌ " + err.message;
  }
}
if ($("#changeNameBtn")) $("#changeNameBtn").onclick = () => openNameModal(true);
if ($("#nmCancel")) $("#nmCancel").onclick = () => openNameModal(false);
if ($("#nameForm")) $("#nameForm").addEventListener("submit", changeUsername);

  $("#emailForm").addEventListener("submit", changeEmail);
  $("#resetBtn").onclick = async () => {
    if (!confirm("確定要重設帳戶？所有持倉、訂單同記錄會被清除，資金會還原至初始金額。")) return;
    try { await api(`${U()}/reset`, {method: "POST"}); toast("帳戶已重設"); refreshAccount(); } catch (e) { toast(e.message); }
  };
  $("#lbRefresh").onclick = loadLeaderboard;
  const uvClose = $("#uvClose");
  if (uvClose) uvClose.onclick = () => openUserView(false);
  const uvModal = $("#userViewModal");
  if (uvModal) uvModal.addEventListener("click", (e) => { if (e.target === uvModal) openUserView(false); });
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    if (uvModal && !uvModal.classList.contains("hidden")) openUserView(false);
    const rm = $("#reasonModal");
    if (rm && !rm.classList.contains("hidden")) openReasonModal(false);
  });
  document.body.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-view-user]");
    if (btn) viewUserPortfolio(btn.getAttribute("data-view-user"));
  });
  const cv = $("#chart");
  cv.addEventListener("mousemove", (e) => drawChart(e.offsetX));
  cv.addEventListener("mouseleave", () => drawChart());
  window.addEventListener("resize", () => drawChart());
  window.addEventListener("hashchange", route);
  wireAiCompanion();
  route();
  api("/api/auth/me").then((me) => { applyMe(me); refreshAll(); fetchMarketSession(); loadHotSymbols(); });
  setInterval(() => { if (!state.user) return; refreshQuote(); refreshAccount(); loadIndices();
    if (!$("#tab-leaderboard").classList.contains("hidden")) loadLeaderboard(); }, 15000);
  setInterval(() => { if (!state.user) return; fetchMarketSession(); }, 60000);
  setInterval(() => { if (!state.user) return; loadHotSymbols(); }, 240000);
}
init();
