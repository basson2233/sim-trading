"use strict";
/* Curriculum / random-practice UI — prefers /api/curriculum/* (no answers in GET).
   Static bank under /static/curriculum is public stem+options only (no answer keys).
   Scoring always goes through POST /api/curriculum/.../submit — never client-side.
   Depends on app.js globals: $, $$, esc, api, toast, state, loadSymbol, refreshAccount */

const CURRICULUM = {
  weekId: "week1-fundamentals", // internal API id only; never shown as "Week 1"
  base: "/static/curriculum/week1",
  bankUrl: "/static/curriculum/mc_bank_fundamentals.json",
  lessonUrl: "/static/curriculum/lesson.md",
  lessonMd: null,
  bank: null,        // public bank (stem+options) when API unavailable
  mc: null,          // active draw / API public shape
  aiLesson: null,    // AI personalised lesson + quiz from /api/me/ai-lesson
  aiRecs: null,      // portfolio-based 3-pick-1 stock recommendations
  aiQuizRetry: false,
  quizHints: {},
  generatorBrief: null,
  pane: "lesson",
  lastSubmit: null,
  fromApi: false,
  displayTitle: "隨機練習",
};

function mdToHtml(md) {
  const lines = String(md || "").replace(/\r\n/g, "\n").split("\n");
  const out = [];
  let i = 0;
  let inUl = false, inOl = false;

  const closeLists = () => {
    if (inUl) { out.push("</ul>"); inUl = false; }
    if (inOl) { out.push("</ol>"); inOl = false; }
  };
  const inline = (s) => esc(s)
    .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
    .replace(/`([^`]+)`/g, "<code>$1</code>");

  while (i < lines.length) {
    const line = lines[i];
    if (/^\|/.test(line) && i + 1 < lines.length && /^\|?\s*-/.test(lines[i + 1])) {
      closeLists();
      const rows = [];
      while (i < lines.length && /^\|/.test(lines[i])) {
        if (!/^\|?\s*-/.test(lines[i])) rows.push(lines[i]);
        i++;
      }
      if (rows.length) {
        const cells = (row) => row.replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());
        const head = cells(rows[0]);
        out.push("<table><thead><tr>" + head.map((c) => `<th>${inline(c)}</th>`).join("") + "</tr></thead><tbody>");
        for (let r = 1; r < rows.length; r++) {
          out.push("<tr>" + cells(rows[r]).map((c) => `<td>${inline(c)}</td>`).join("") + "</tr>");
        }
        out.push("</tbody></table>");
      }
      continue;
    }
    if (/^###\s+/.test(line)) { closeLists(); out.push(`<h3>${inline(line.replace(/^###\s+/, ""))}</h3>`); i++; continue; }
    if (/^##\s+/.test(line)) { closeLists(); out.push(`<h2>${inline(line.replace(/^##\s+/, ""))}</h2>`); i++; continue; }
    if (/^#\s+/.test(line)) { closeLists(); out.push(`<h1>${inline(line.replace(/^#\s+/, ""))}</h1>`); i++; continue; }
    if (/^[-*]\s+/.test(line)) {
      if (inOl) { out.push("</ol>"); inOl = false; }
      if (!inUl) { out.push("<ul>"); inUl = true; }
      out.push(`<li>${inline(line.replace(/^[-*]\s+/, "").replace(/^\[[ xX]\]\s*/, ""))}</li>`);
      i++; continue;
    }
    if (/^\d+\.\s+/.test(line)) {
      if (inUl) { out.push("</ul>"); inUl = false; }
      if (!inOl) { out.push("<ol>"); inOl = true; }
      out.push(`<li>${inline(line.replace(/^\d+\.\s+/, ""))}</li>`);
      i++; continue;
    }
    if (/^\s*$/.test(line)) { closeLists(); i++; continue; }
    closeLists();
    out.push(`<p>${inline(line)}</p>`);
    i++;
  }
  closeLists();
  return out.join("\n");
}

function shuffleInPlace(arr) {
  for (let i = arr.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1));
    const t = arr[i];
    arr[i] = arr[j];
    arr[j] = t;
  }
  return arr;
}

function shuffleCopy(arr) {
  return shuffleInPlace(arr.slice());
}

function sampleQuestions(bankQs, n) {
  const pool = shuffleCopy(bankQs || []);
  const count = Math.min(Math.max(1, n || 7), pool.length || 0);
  return pool.slice(0, count);
}

function publicOnlyQuestions(questions) {
  return (questions || []).map((q) => ({
    id: q.id,
    stem: q.stem,
    choices: (q.choices || []).map((c) => ({ key: c.key, text: c.text })),
  }));
}

function applyDrawFromBank() {
  const bank = CURRICULUM.bank;
  if (!bank) return;
  const drawN = bank.drawCount || 7;
  const qs = sampleQuestions(publicOnlyQuestions(bank.questions || []), drawN);
  CURRICULUM.mc = {
    weekId: CURRICULUM.weekId, // keep internal compliance key
    title: bank.title || "基本面選股入門",
    passScore: bank.passScore || 5,
    total: qs.length,
    drawCount: drawN,
    bankSize: (bank.questions || []).length,
    universe: bank.universe || [],
    compliance: bank.compliance,
    questions: qs,
    mode: "random",
    userStatus: (CURRICULUM.mc && CURRICULUM.mc.userStatus) || {},
  };
}

function reshuffleActiveQuestions() {
  if (CURRICULUM.bank && !CURRICULUM.fromApi) {
    applyDrawFromBank();
    return;
  }
  if (CURRICULUM.mc && Array.isArray(CURRICULUM.mc.questions)) {
    CURRICULUM.mc.questions = shuffleCopy(CURRICULUM.mc.questions);
  }
}

function attemptKey() {
  const user = (state && state.user) || "anon";
  return `simCurriculumAttempt:${user}:${CURRICULUM.weekId}`;
}

function loadLocalAttempt() {
  try {
    const raw = localStorage.getItem(attemptKey());
    return raw ? JSON.parse(raw) : null;
  } catch { return null; }
}

function saveLocalAttempt(data) {
  try { localStorage.setItem(attemptKey(), JSON.stringify(data)); } catch {}
}

async function loadStaticBundle() {
  let lessonMd = "";
  let bank = null;

  const lessonTries = [CURRICULUM.lessonUrl, `${CURRICULUM.base}/lesson.md`];
  for (const url of lessonTries) {
    try {
      const mdRes = await fetch(url);
      if (mdRes.ok) { lessonMd = await mdRes.text(); break; }
    } catch {}
  }

  // Public static banks must not carry answer keys; strip defensively if a stale deploy does.
  const bankTries = [
    CURRICULUM.bankUrl,
    "/static/curriculum/fundamentals/mc_bank.json",
  ];
  for (const url of bankTries) {
    try {
      const bankRes = await fetch(url);
      if (bankRes.ok) { bank = await bankRes.json(); break; }
    } catch {}
  }

  if (!bank) {
    const mcRes = await fetch(`${CURRICULUM.base}/mc.json`);
    if (!mcRes.ok) throw new Error("無法載入本地教材／題庫");
    const mc = await mcRes.json();
    bank = {
      bankId: mc.weekId || CURRICULUM.weekId,
      title: mc.title,
      drawCount: mc.total || (mc.questions || []).length || 7,
      passScore: mc.passScore || 5,
      universe: mc.universe || [],
      compliance: mc.compliance,
      questions: mc.questions || [],
    };
  }

  if (!lessonMd) throw new Error("無法載入本地教材");

  bank.questions = publicOnlyQuestions(bank.questions || []);
  CURRICULUM.lessonMd = lessonMd;
  CURRICULUM.bank = bank;
  CURRICULUM.fromApi = false;
  applyDrawFromBank();
}

async function fetchCurriculum() {
  // Prefer live API (strips answers); fall back to static bank for offline / pre-deploy.
  try {
    const data = await api("/api/curriculum/week/current");
    CURRICULUM.fromApi = true;
    CURRICULUM.weekId = data.weekId || CURRICULUM.weekId;
    CURRICULUM.lessonMd = data.lesson || "";
    const qs = shuffleCopy(data.questions || []);
    CURRICULUM.mc = {
      weekId: data.weekId,
      title: data.title,
      passScore: data.passScore,
      total: data.total != null ? data.total : qs.length,
      drawCount: data.drawCount != null ? data.drawCount : (data.total != null ? data.total : qs.length),
      bankSize: data.bankSize != null ? data.bankSize : null,
      universe: data.universe || [],
      compliance: data.compliance,
      questions: qs,
      userStatus: data.userStatus || {},
    };
    CURRICULUM.bank = null;
    if (!CURRICULUM.lessonMd) {
      for (const url of [CURRICULUM.lessonUrl, `${CURRICULUM.base}/lesson.md`]) {
        try {
          const mdRes = await fetch(url);
          if (mdRes.ok) { CURRICULUM.lessonMd = await mdRes.text(); break; }
        } catch {}
      }
    }
    return;
  } catch (e) {
    /* API missing or error → static */
  }
  await loadStaticBundle();
}

function renderUniverseChips(matched) {
  const aiRecs = CURRICULUM.aiRecs;
  if (aiRecs && Array.isArray(aiRecs.items) && aiRecs.items.length) {
    $("#learnUniverseChips").innerHTML = aiRecs.items.map((it) => {
      const sym = it.symbol;
      const bought = !!it.bought;
      return `<span class="chip ${bought ? "held" : "in-pool"}" data-learn-sym="${esc(sym)}" title="${esc(it.name || sym)} · ${bought ? "已買入" : "點擊去交易"}">${esc(sym)}${bought ? " ✓" : ""}</span>`;
    }).join("");
    return;
  }
  const uni = (CURRICULUM.mc && CURRICULUM.mc.universe) || [];
  const held = new Set(
    (matched && matched.length)
      ? matched.map((s) => String(s).toUpperCase())
      : ((state.portfolio && state.portfolio.positions) || []).map((p) => String(p.symbol).toUpperCase())
  );
  $("#learnUniverseChips").innerHTML = uni.map((s) => {
    const on = held.has(String(s).toUpperCase());
    return `<span class="chip ${on ? "held" : "in-pool"}" data-learn-sym="${esc(s)}" title="${on ? "你持有中" : "撳去交易"}">${esc(s)}${on ? " ✓" : ""}</span>`;
  }).join("") || `<span class="muted">未有推薦標的</span>`;
}

function showLearnPane(name) {
  stopLessonVoice();
  if (name !== "lesson") toggleLessonFullscreen(false);
  CURRICULUM.pane = name;
  $$("#learnSubtabs button").forEach((b) => b.classList.toggle("on", b.dataset.learn === name));
  $("#learnLesson").classList.toggle("hidden", name !== "lesson");
  $("#learnMc").classList.toggle("hidden", name !== "mc");
  $("#learnStatus").classList.toggle("hidden", name !== "status");
  if (name === "status") renderCompliancePanel();
}

const lessonBook = {
  lessonId: null,
  pages: [],
  index: 0,
  loadingMap: {},
  isHistorical: false,
  latestId: null,
  voiceHooked: false,
  fullscreen: false,
  artStyle: "",
};

function curLessonArtStyle() {
  return "";
}

function toggleLessonFullscreen(force) {
  const wrap = $("#lessonMangaWrap");
  const next = typeof force === "boolean" ? force : !lessonBook.fullscreen;
  lessonBook.fullscreen = wrap ? next : false;
  if (wrap) wrap.classList.toggle("is-fullscreen", lessonBook.fullscreen);
  document.body.classList.toggle("manga-fs-lock", lessonBook.fullscreen);
  const topBtn = $("#learnTopFsBtn");
  const innerBtn = $("#lessonFsBtn");
  [topBtn, innerBtn].filter(Boolean).forEach((b) => {
    b.textContent = lessonBook.fullscreen ? "✕ 退出全屏 (Esc)" : "⛶ 全屏看漫畫";
  });
}

function getLessonVoiceCtrl() {
  return (typeof window.getTradeAiCtrl === "function") ? window.getTradeAiCtrl() : null;
}

function stopLessonVoice() {
  const ctrl = getLessonVoiceCtrl();
  if (ctrl && ctrl.isSpeaking()) ctrl.stopSpeak();
}

function ensureLessonPageImage(idx) {
  const p = lessonBook.pages[idx];
  if (!p || p.image_url || lessonBook.loadingMap[idx] || !lessonBook.lessonId) return;
  lessonBook.loadingMap[idx] = true;
  const myLessonId = lessonBook.lessonId;
  api("/api/ai/comic-page", {
    method: "POST",
    body: {
      visual_prompt: p.visual_prompt || p.caption || p.title || "",
      page_num: idx + 1,
      scene_mode: p.mode === "ppt" ? "ppt" : "story",
      record_kind: "lesson",
      record_id: myLessonId,
      page_index: idx,
      art_style: lessonBook.artStyle || curLessonArtStyle(),
    },
  })
    .then((res) => {
      if (lessonBook.lessonId !== myLessonId || !res || !res.image_url) return;
      p.image_url = res.image_url;
      if (lessonBook.index === idx) renderLessonMangaPage(idx, null);
    })
    .catch(() => {})
    .finally(() => { lessonBook.loadingMap[idx] = false; });
}

function syncLessonReadBtn() {
  const btn = $("#lessonReadBtn");
  const ctrl = getLessonVoiceCtrl();
  if (!btn || !ctrl) return;
  const speaking = ctrl.isSpeaking();
  btn.textContent = speaking ? "⏹️ 停止朗讀" : "🔊 朗讀本頁";
  btn.classList.toggle("stop-voice", speaking);
  btn.classList.toggle("ghost", !speaking);
}

function renderLessonMangaPage(idx, flipDir) {
  const card = $("#lessonComicCard");
  const pages = lessonBook.pages || [];
  if (!card || !pages.length) return;
  const total = pages.length;
  lessonBook.index = Math.max(0, Math.min(total - 1, idx));
  const p = pages[lessonBook.index];

  ensureLessonPageImage(lessonBook.index);
  if (lessonBook.index + 1 < total) ensureLessonPageImage(lessonBook.index + 1);

  card.classList.remove("flip-next", "flip-prev");
  if (flipDir === "next" || flipDir === "prev") {
    void card.offsetWidth;
    card.classList.add(flipDir === "next" ? "flip-next" : "flip-prev");
  }

  const isPpt = p.mode === "ppt" && p.ppt_slide;
  const imgHtml = p.image_url
    ? `<img src="${esc(p.image_url)}" alt="">`
    : `<div class="comic-page-loading">🎨 正在繪製第 ${lessonBook.index + 1} 頁${isPpt ? "研討室 PPT 講解圖" : "真實劇情插圖"}…</div>`;

  const cleanLoc = window.SimComicBubbles ? window.SimComicBubbles.cleanLocation(p.location || "") : (p.location || "");
  const chapterLoc = cleanLoc ? `<span class="manga-loc-pill">📍 ${esc(cleanLoc)}</span>` : "";
  const chapterBarHtml =
    `<div class="manga-chapter-bar">` +
      `<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">` +
        `<span>${isPpt ? "📊" : "🎬"} ${esc(p.title || ("第 " + (lessonBook.index + 1) + " 頁"))}</span>` +
        chapterLoc +
      `</div>` +
      `<div style="display:flex;align-items:center;gap:8px">` +
        `<span class="muted" style="font-size:11px;font-weight:500">🖐️ 對話泡泡可拖動</span>` +
        `<button type="button" id="lessonFsBtn" class="btn ghost small">${lessonBook.fullscreen ? "✕ 退出全屏 (Esc)" : "⛶ 全屏看漫畫"}</button>` +
      `</div>` +
    `</div>`;

  if (isPpt) {
    const slide = p.ppt_slide;
    const mLeft = slide.metric_left;
    const mRight = slide.metric_right;
    const metricsHtml = (mLeft || mRight)
      ? `<div class="ppt-metrics">` +
          (mLeft ? `<div class="ppt-metric-box"><span>${esc(mLeft.label || "")}</span><strong>${esc(mLeft.value || "")}</strong></div>` : "") +
          (mRight ? `<div class="ppt-metric-box target"><span>${esc(mRight.label || "")}</span><strong>${esc(mRight.value || "")}</strong></div>` : "") +
        `</div>`
      : "";
    const bulletsHtml = (slide.bullets || []).map((b) => `<li>${esc(b)}</li>`).join("");

    card.innerHTML =
      chapterBarHtml +
      `<div class="ppt-stage-grid">` +
        `<div class="ppt-anime-side">` +
          `<div class="comic-book-img-wrap">${imgHtml}</div>` +
        `</div>` +
        `<div class="ppt-slide-card">` +
          `<div class="ppt-deck-bar"><span>📈 ${esc(slide.deck_tag || "長期投資核心課件")}</span><span>SLIDE ${lessonBook.index + 1}</span></div>` +
          `<h3>${esc(slide.slide_title || p.title || "")}</h3>` +
          metricsHtml +
          `<ul class="ppt-bullets">${bulletsHtml}</ul>` +
        `</div>` +
      `</div>` +
      `<div class="lesson-manga-notes">` +
        `<div class="lesson-manga-cap"></div>` +
        (p.key_point ? `<div class="lesson-key-point"></div>` : "") +
      `</div>`;
    const imgWrap = card.querySelector(".comic-book-img-wrap");
    if (window.SimComicBubbles && imgWrap) window.SimComicBubbles.mountBubbles(imgWrap, p);
    card.querySelector(".lesson-manga-cap").textContent = p.caption || "";
    if (p.key_point) {
      card.querySelector(".lesson-key-point").textContent = `📌 長期投資重點：${p.key_point}`;
    }
  } else {
    card.innerHTML =
      chapterBarHtml +
      `<div class="comic-book-img-wrap">${imgHtml}</div>` +
      `<div class="lesson-manga-notes">` +
        `<div class="lesson-manga-cap"></div>` +
        (p.key_point ? `<div class="lesson-key-point"></div>` : "") +
      `</div>`;
    const imgWrap = card.querySelector(".comic-book-img-wrap");
    if (window.SimComicBubbles && imgWrap) window.SimComicBubbles.mountBubbles(imgWrap, p);
    card.querySelector(".lesson-manga-cap").textContent = p.caption || "";
    if (p.key_point) {
      card.querySelector(".lesson-key-point").textContent = `📌 本頁重點：${p.key_point}`;
    }
  }
  const innerFsBtn = $("#lessonFsBtn");
  if (innerFsBtn) innerFsBtn.addEventListener("click", () => toggleLessonFullscreen());

  const counter = $("#lessonPageCounter");
  const dots = $("#lessonPageDots");
  const prevBtn = $("#lessonPrevBtn");
  const nextBtn = $("#lessonNextBtn");
  const goQuizBtn = $("#lessonGoQuizBtn");
  if (counter) counter.textContent = `第 ${lessonBook.index + 1} / ${total} 頁`;
  if (prevBtn) prevBtn.disabled = lessonBook.index === 0;
  if (nextBtn) {
    nextBtn.disabled = lessonBook.index === total - 1;
    nextBtn.textContent = lessonBook.index === total - 1 ? "已到最後一頁 ✓" : "下一頁 ▶";
  }
  if (goQuizBtn) goQuizBtn.classList.toggle("hidden", lessonBook.index !== total - 1);
  if (dots) {
    dots.innerHTML = pages.map((_, i) =>
      `<button type="button" class="comic-dot${i === lessonBook.index ? " on" : ""}" data-lpage="${i}" aria-label="教材第 ${i + 1} 頁"></button>`
    ).join("");
  }
  syncLessonReadBtn();
}

function renderGeneratorBriefBox() { return ""; }
function _legacyBriefBox() {
  const b = CURRICULUM.generatorBrief;
  if (!b || (!b.prompt_text && !b.suggestions)) return "";
  const targetLabel = b.target === "lesson" ? "僅教材" : (b.target === "comic" ? "僅投資漫畫" : "教材 ＋ 投資漫畫");
  return (
    `<div id="advisorBriefBox" class="advisor-brief-box">` +
      `<div class="advisor-brief-head">` +
        `<span>🧠 Evelyn 給生成 AI 的提示詞指令（${esc(targetLabel)}）</span>` +
        `<button type="button" class="btn ghost small" id="briefAskAgainBtn">💬 請顧問再修改</button>` +
      `</div>` +
      (b.suggestions ? `<div class="advisor-brief-sugg">💡 <b>顧問診斷建議：</b>${esc(b.suggestions)}</div>` : "") +
      `<textarea id="briefPromptInput" class="advisor-brief-textarea" maxlength="800" placeholder="生成 AI 將優先按這段提示詞創作…">${esc(b.prompt_text || "")}</textarea>` +
      `<div class="advisor-brief-actions">` +
        `<button type="button" class="btn primary small" id="briefApplyGenBtn">✨ 按此提示詞重新生成教材</button>` +
        `<button type="button" class="btn ghost small" id="briefSaveBtn">💾 保存修改</button>` +
        `<button type="button" class="btn ghost small" id="briefClearBtn">✕ 清除</button>` +
      `</div>` +
    `</div>`
  );
}

function paintAiLessonView(ai, levels, generating) {
  CURRICULUM.displayTitle = "AI 專屬教材";
  $("#learnTitle").textContent = CURRICULUM.displayTitle;
  $("#learnWeekBadge").textContent = `Lv.${ai.level} ${ai.level_name}・${ai.level_topic}`;

  const genNote = generating
    ? `<div class="lv-note">⏳ AI 顧問正在決定教材內容與 3 題小測，再推導漫畫提示詞生成中…</div>`
    : "";
  const dirNote = (ai.director_note || ai.comic_prompt)
    ? `<div class="director-note">` +
        (ai.director_note ? `<div>🧠 <b>AI 顧問教學決策</b>：${esc(ai.director_note)}</div>` : "") +
        (ai.comic_prompt ? `<div style="margin-top:4px;color:#e9d5ff">🎨 <b>根據本課教材推導的漫畫提示詞</b>：${esc(ai.comic_prompt)}</div>` : "") +
      `</div>`
    : "";
  const histBanner = lessonBook.isHistorical
    ? `<div class="hist-banner"><span>📜 正在回看往期漫畫教材（${esc(ai.title || "")}）</span><button type="button" class="btn ghost small" id="lessonBackLatestBtn">↩️ 返回最新一期教材</button></div>`
    : "";
  const src = ai.comic_title ? `<div class="lv-note">📖 根據漫畫《${esc(ai.comic_title)}》生成</div>` : "";
  const actions =
    `<div class="lv-actions">` +
      `<button type="button" class="btn primary small" id="aiAdvisorPlanBtn">🧠 讓 AI 顧問重新規劃教材（含 3 題小測＋漫畫提示詞）</button>` +
      `<button type="button" class="btn ghost small" id="learnLibraryBtn">📚 漫畫／教材歷史記錄</button>` +
      `<span class="muted">由 AI 顧問決定教什麼、出 3 題小測，再按教材推導漫畫提示詞</span>` +
    `</div>` +
    renderGeneratorBriefBox();

  const pages = Array.isArray(ai.pages) && ai.pages.length ? ai.pages : [];
  lessonBook.lessonId = ai.id;
  lessonBook.artStyle = ai.art_style || "";
  lessonBook.pages = pages.map((p) => Object.assign({}, p));
  lessonBook.index = 0;
  lessonBook.loadingMap = {};

  const mangaReaderHtml = pages.length
    ? `<div id="lessonMangaWrap" class="lesson-manga-wrap${lessonBook.fullscreen ? " is-fullscreen" : ""}">` +
        `<div class="lesson-manga-head-title"><h2 style="margin:4px 0 8px;font-size:18px">${esc(ai.title || "")}</h2></div>` +
        `<div id="lessonComicStage" class="comic-book-stage"><div id="lessonComicCard" class="comic-page-card"></div></div>` +
        `<div class="comic-nav-bar">` +
          `<button type="button" id="lessonPrevBtn" class="btn ghost">◀ 上一頁</button>` +
          `<div class="comic-nav-mid">` +
            `<span id="lessonPageCounter" class="comic-page-counter">第 1 / ${pages.length} 頁</span>` +
            `<div id="lessonPageDots" class="comic-page-dots"></div>` +
          `</div>` +
          `<div style="display:flex;gap:8px;flex-wrap:wrap">` +
            `<button type="button" id="lessonReadBtn" class="btn ghost small">🔊 朗讀本頁</button>` +
            `<button type="button" id="lessonNextBtn" class="btn primary">下一頁 ▶</button>` +
            `<button type="button" id="lessonGoQuizBtn" class="btn primary hidden">✍️ 去完成本課小測 →</button>` +
          `</div>` +
        `</div>` +
      `</div>` +
      `<details class="lesson-full-md"><summary>📄 展開全課文字講義總覽</summary><div style="margin-top:10px">${mdToHtml(ai.markdown)}</div></details>`
    : mdToHtml(ai.markdown);

  $("#learnLesson").innerHTML = renderLevelBar(ai, levels) + genNote + dirNote + histBanner + src + actions + mangaReaderHtml;

  if (pages.length) {
    renderLessonMangaPage(0, null);
    if ($("#lessonPrevBtn")) {
      $("#lessonPrevBtn").addEventListener("click", () => {
        if (lessonBook.index > 0) {
          stopLessonVoice();
          renderLessonMangaPage(lessonBook.index - 1, "prev");
        }
      });
    }
    if ($("#lessonNextBtn")) {
      $("#lessonNextBtn").addEventListener("click", () => {
        if (lessonBook.index + 1 < lessonBook.pages.length) {
          stopLessonVoice();
          renderLessonMangaPage(lessonBook.index + 1, "next");
        }
      });
    }
    if ($("#lessonPageDots")) {
      $("#lessonPageDots").addEventListener("click", (e) => {
        const d = e.target.closest("[data-lpage]");
        if (!d) return;
        const target = Number(d.dataset.lpage);
        if (!isNaN(target) && target !== lessonBook.index) {
          stopLessonVoice();
          renderLessonMangaPage(target, target > lessonBook.index ? "next" : "prev");
        }
      });
    }
    if ($("#lessonGoQuizBtn")) {
      $("#lessonGoQuizBtn").addEventListener("click", () => showLearnPane("mc"));
    }
    const readBtn = $("#lessonReadBtn");
    const ctrl = getLessonVoiceCtrl();
    if (readBtn && ctrl) {
      if (!lessonBook.voiceHooked) {
        lessonBook.voiceHooked = true;
        ctrl.onSpeakingChange(() => syncLessonReadBtn());
      }
      readBtn.addEventListener("click", () => {
        if (ctrl.isSpeaking()) {
          ctrl.stopSpeak();
          return;
        }
        const p = lessonBook.pages[lessonBook.index];
        if (p) {
          const spoken = (window.SimComicBubbles
            ? window.SimComicBubbles.extractBubbles(p).map((b) => b.text).join("。")
            : (p.dialogue || "")).trim();
          const slideText = (p.mode === "ppt" && p.ppt_slide && Array.isArray(p.ppt_slide.bullets))
            ? ("。" + p.ppt_slide.bullets.join("。"))
            : "";
          ctrl.speak(((spoken || p.caption || "").trim() + slideText), "speaking");
        }
      });
    }
  }

  if ($("#lessonBackLatestBtn")) {
    $("#lessonBackLatestBtn").addEventListener("click", async () => {
      stopLessonVoice();
      lessonBook.isHistorical = false;
      await renderLesson();
      renderMcForm();
    });
  }
  wireLessonActionButtons();
}

function wireLessonActionButtons() {
  if (typeof window.syncSimArtStyleUi === "function") window.syncSimArtStyleUi();
  const libBtn = $("#learnLibraryBtn");
  if (libBtn && typeof window.openAiLibraryModal === "function") {
    libBtn.addEventListener("click", () => window.openAiLibraryModal("lesson"));
  }
  const briefAskAgain = $("#briefAskAgainBtn");
  if (briefAskAgain) {
    briefAskAgain.addEventListener("click", () => {
      if (typeof window.openAdvisorForTextbook === "function") {
        window.openAdvisorForTextbook();
      }
    });
  }
  const briefSaveBtn = $("#briefSaveBtn");
  if (briefSaveBtn) {
    briefSaveBtn.addEventListener("click", async () => {
      const inp = $("#briefPromptInput");
      const txt = inp ? inp.value.trim() : "";
      const cur = CURRICULUM.generatorBrief || {};
      try {
        const res = await api("/api/me/ai-generator-brief", {
          method: "POST",
          body: {
            prompt_text: txt,
            target: cur.target || "both",
            art_style: curLessonArtStyle() || cur.art_style || "",
            suggestions: cur.suggestions || "",
          },
        });
        CURRICULUM.generatorBrief = res && res.brief ? res.brief : null;
        toast("已保存提示詞給生成 AI！");
        if (!CURRICULUM.generatorBrief) await renderLesson();
      } catch (e) { toast(e.message || "保存失敗"); }
    });
  }
  const briefClearBtn = $("#briefClearBtn");
  if (briefClearBtn) {
    briefClearBtn.addEventListener("click", async () => {
      try {
        await api("/api/me/ai-generator-brief", {
          method: "POST",
          body: { prompt_text: "", target: "both", art_style: "", suggestions: "" },
        });
        CURRICULUM.generatorBrief = null;
        await renderLesson();
      } catch (e) { toast(e.message || "清除失敗"); }
    });
  }
  const briefApplyGenBtn = $("#briefApplyGenBtn");
  if (briefApplyGenBtn) {
    briefApplyGenBtn.addEventListener("click", async () => {
      const inp = $("#briefPromptInput");
      const promptTxt = inp ? inp.value.trim() : "";
      const cur = CURRICULUM.generatorBrief || {};
      stopLessonVoice();
      briefApplyGenBtn.disabled = true;
      briefApplyGenBtn.textContent = "⏳ 照提示詞重新生成中（約 25 秒）…";
      CURRICULUM.aiQuizRetry = false;
      lessonBook.isHistorical = false;
      try {
        await api("/api/me/ai-generator-brief", {
          method: "POST",
          body: {
            prompt_text: promptTxt,
            target: cur.target || "both",
            art_style: curLessonArtStyle() || cur.art_style || "",
            suggestions: cur.suggestions || "",
          },
        });
        const res = await api("/api/me/ai-lesson/generate", {
          method: "POST",
          body: { art_style: curLessonArtStyle(), advisor_prompt: promptTxt },
        });
        if (res && res.lesson) CURRICULUM.aiLesson = res.lesson;
        if (res && res.recommendations) CURRICULUM.aiRecs = res.recommendations;
        if (res && res.generator_brief !== undefined) CURRICULUM.generatorBrief = res.generator_brief;
      } catch (e) { toast(e.message || "生成失敗"); }
      await renderLesson();
      renderMcForm();
      updateSideSummary();
      if (CURRICULUM.pane === "status") renderCompliancePanel();
    });
  }
  const btn = $("#aiAdvisorPlanBtn");
  if (btn) {
    btn.addEventListener("click", async () => {
      stopLessonVoice();
      btn.disabled = true;
      btn.textContent = "🧠 AI 顧問思考教什麼＋出 3 題小測 → 再依教材推導漫畫提示詞（約 25 秒）…";
      CURRICULUM.aiQuizRetry = false;
      lessonBook.isHistorical = false;
      try {
        const res = await api("/api/me/ai-lesson/generate", {
          method: "POST",
          body: { art_style: curLessonArtStyle() },
        });
        if (res && res.lesson) CURRICULUM.aiLesson = res.lesson;
        if (res && res.recommendations) CURRICULUM.aiRecs = res.recommendations;
        if (res && res.generator_brief !== undefined) CURRICULUM.generatorBrief = res.generator_brief;
      } catch (e) { toast(e.message); }
      await renderLesson();
      renderMcForm();
      updateSideSummary();
      if (CURRICULUM.pane === "status") renderCompliancePanel();
    });
  }
}

window.openSavedAiLesson = (lessonObj) => {
  if (!lessonObj) return;
  stopLessonVoice();
  CURRICULUM.aiLesson = lessonObj;
  CURRICULUM.aiQuizRetry = false;
  lessonBook.isHistorical = !!(lessonBook.latestId && lessonObj.id !== lessonBook.latestId);
  paintAiLessonView(lessonObj, CURRICULUM.aiLevels || [], false);
  showLearnPane("lesson");
  renderMcForm();
  renderUniverseChips();
  updateSideSummary();
};

window.onGeneratorBriefUpdated = (brief, triggered) => {
  CURRICULUM.generatorBrief = brief || null;
  if (triggered) CURRICULUM._wasGenerating = true;
  if ($("#tab-learn") && !$("#tab-learn").classList.contains("hidden")) {
    renderLesson().then(() => renderMcForm());
  }
};

window.onAiLibraryDeleted = (kind, itemId) => {
  if (kind === "lesson" && CURRICULUM.aiLesson && CURRICULUM.aiLesson.id === itemId) {
    lessonBook.isHistorical = false;
    renderLesson().then(() => renderMcForm());
  }
};

function renderLevelBar(ai, levels) {
  const lv = ai ? ai.level : 0;
  const lvPassed = (ai && ai.quiz && ai.quiz.level_passed) || {};
  const steps = (levels || []).map((l) => {
    const done = !!lvPassed[String(l.level)];
    const cls = done ? "done" : (l.level === lv ? "on" : "");
    return `<div class="lv-step ${cls}" title="${esc(l.topic)}"><b>Lv.${l.level}${done ? " ✓" : ""}</b><span>${esc(l.name)}</span></div>`;
  }).join("");
  return `<div class="lv-bar">${steps}</div>`;
}
function _legacyLevelBar(ai, levels) {
  const lv = ai ? ai.level : 0;
  const steps = (levels || []).map((l) => {
    const cls = l.level < lv ? "done" : (l.level === lv ? "on" : "");
    return `<div class="lv-step ${cls}" title="${esc(l.topic)}"><b>Lv.${l.level}</b><span>${esc(l.name)}</span></div>`;
  }).join("");
  return `<div class="lv-bar">${steps}</div>`;
}

async function fetchAiLesson() {
  try { return await api("/api/me/ai-lesson"); } catch { return null; }
}

let aiLessonPollTimer = null;
async function renderLesson() {
  const wasGenerating = !!CURRICULUM._wasGenerating;
  $("#learnTitle").textContent = CURRICULUM.displayTitle;
  const data = await fetchAiLesson();
  const ai = data && data.lesson;
  const levels = (data && data.levels) || [];
  const generating = !!(data && data.generating);
  CURRICULUM.aiLevels = levels;
  CURRICULUM.aiLesson = ai || null;
  if (data && data.generator_brief !== undefined) CURRICULUM.generatorBrief = data.generator_brief;
  lessonBook.latestId = ai ? ai.id : null;
  lessonBook.isHistorical = false;
  if (data && data.recommendations) CURRICULUM.aiRecs = data.recommendations;
  CURRICULUM._wasGenerating = generating;

  if (ai) {
    paintAiLessonView(ai, levels, generating);
  } else {
    lessonBook.lessonId = null;
    lessonBook.pages = [];
    $("#learnWeekBadge").textContent = (CURRICULUM.mc && CURRICULUM.mc.title) || "基本面選股入門";
    const genNote = generating
      ? `<div class="lv-note">⏳ AI 正在根據你剛看的漫畫生成新漫畫教材、配套小測與持倉推薦…</div>`
      : "";
    const actions =
      `<div class="lv-actions">` +
        `<button type="button" class="btn primary small" id="aiAdvisorPlanBtn">🧠 讓 AI 顧問規劃我的專屬漫畫教材（含 3 題小測）</button>` +
        `<button type="button" class="btn ghost small" id="learnLibraryBtn">📚 漫畫／教材歷史記錄</button>` +
        `<span class="muted">由 AI 顧問決定教什麼、出 3 題小測，再按教材推導漫畫提示詞</span>` +
      `</div>` +
      renderGeneratorBriefBox();
    const intro = levels.length
      ? `<div class="lv-note">生成一次「📖 投資漫畫」或點擊下方按鈕後，AI 會根據你的交易和漫畫內容，從 Lv.1 到 Lv.3 生成漫畫課本（每級 1 題、答對才升級；答對 Lv.3 後買入推薦股享該股 +1% 收益加成，上限計入 USD 100,000）。</div>`
      : "";
    $("#learnLesson").innerHTML = (levels.length ? renderLevelBar(null, levels) : "") + genNote + intro + (levels.length ? actions : "") + mdToHtml(CURRICULUM.lessonMd);
    wireLessonActionButtons();
  }
  clearTimeout(aiLessonPollTimer);
  if (generating) {
    aiLessonPollTimer = setTimeout(() => { renderLesson(); }, 5000);
  } else if (wasGenerating) {
    CURRICULUM.aiQuizRetry = false;
    renderMcForm();
    updateSideSummary();
    if (CURRICULUM.pane === "status") renderCompliancePanel();
  }
  renderUniverseChips();
  updateSideSummary();
}

function currentAttemptView() {
  if (CURRICULUM.lastSubmit) return CURRICULUM.lastSubmit;
  const local = loadLocalAttempt();
  if (local) return local;
  const us = CURRICULUM.mc && CURRICULUM.mc.userStatus;
  if (us && us.submitted) {
    return { score: us.mcScore, passed: !!us.mcPassed, total: CURRICULUM.mc.total, source: "server-status" };
  }
  return null;
}

function renderQuizHintPptCard(slot, hint, lessonId, qid, qNum, triggerBtn) {
  if (!slot || !hint) return;
  slot.classList.remove("hidden");
  slot.dataset.loaded = "1";
  const slide = hint.ppt_slide || {};
  const mLeft = slide.metric_left;
  const mRight = slide.metric_right;
  const metricsHtml = (mLeft || mRight)
    ? `<div class="ppt-metrics">` +
        (mLeft ? `<div class="ppt-metric-box"><span>${esc(mLeft.label || "")}</span><strong>${esc(mLeft.value || "")}</strong></div>` : "") +
        (mRight ? `<div class="ppt-metric-box target"><span>${esc(mRight.label || "")}</span><strong>${esc(mRight.value || "")}</strong></div>` : "") +
      `</div>`
    : "";
  const bulletsHtml = (slide.bullets || []).map((b) => `<li>${esc(b)}</li>`).join("");
  const imgHtml = hint.image_url
    ? `<img src="${esc(hint.image_url)}" alt="">`
    : `<div class="comic-page-loading">🎨 正在繪製第 ${qNum} 題漫畫風 PPT 插圖…</div>`;

  slot.innerHTML =
    `<div class="comic-page-card mc-hint-card">` +
      `<div class="manga-chapter-bar">` +
        `<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">` +
          `<span>💡 第 ${qNum} 題・AI 漫畫風 PPT 解題提示</span>` +
          `<span class="manga-loc-pill">📍 ${esc(hint.location || "導師研討室")}</span>` +
        `</div>` +
        `<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">` +
          `<span class="muted" style="font-size:11px;font-weight:500">🖐️ 對話泡泡可拖動</span>` +
          `<button type="button" class="btn ghost small mc-hint-read-btn">🔊 朗讀提示</button>` +
          `<button type="button" class="btn ghost small mc-hint-close-btn">✕ 收起</button>` +
        `</div>` +
      `</div>` +
      `<div class="ppt-stage-grid">` +
        `<div class="ppt-anime-side">` +
          `<div class="comic-book-img-wrap">${imgHtml}</div>` +
        `</div>` +
        `<div class="ppt-slide-card">` +
          `<div class="ppt-deck-bar"><span>📈 ${esc(slide.deck_tag || `小測第 ${qNum} 題 · AI 提示 PPT`)}</span><span>HINT SLIDE</span></div>` +
          `<h3>${esc(slide.slide_title || hint.title || "")}</h3>` +
          metricsHtml +
          `<ul class="ppt-bullets">${bulletsHtml}</ul>` +
        `</div>` +
      `</div>` +
      `<div class="lesson-manga-notes">` +
        `<div class="lesson-manga-cap"></div>` +
        (hint.key_point ? `<div class="lesson-key-point"></div>` : "") +
      `</div>` +
    `</div>`;

  const imgWrap = slot.querySelector(".comic-book-img-wrap");
  if (window.SimComicBubbles && imgWrap) window.SimComicBubbles.mountBubbles(imgWrap, hint);
  const capEl = slot.querySelector(".lesson-manga-cap");
  if (capEl) capEl.textContent = hint.caption || "";
  const kpEl = slot.querySelector(".lesson-key-point");
  if (kpEl && hint.key_point) kpEl.textContent = `📌 破題錦囊：${hint.key_point}`;

  const closeBtn = slot.querySelector(".mc-hint-close-btn");
  if (closeBtn) {
    closeBtn.onclick = () => {
      stopLessonVoice();
      slot.classList.add("hidden");
      if (triggerBtn) triggerBtn.textContent = "🤖 AI 提示";
    };
  }
  const readBtn = slot.querySelector(".mc-hint-read-btn");
  const ctrl = getLessonVoiceCtrl();
  if (readBtn && ctrl) {
    readBtn.onclick = () => {
      if (ctrl.isSpeaking()) {
        ctrl.stopSpeak();
        readBtn.textContent = "🔊 朗讀提示";
        return;
      }
      const spoken = (window.SimComicBubbles
        ? window.SimComicBubbles.extractBubbles(hint).map((b) => b.text).join("。")
        : (hint.dialogue || "")).trim();
      const slideTxt = Array.isArray(slide.bullets) ? ("。" + slide.bullets.join("。")) : "";
      ctrl.speak(((spoken || hint.caption || "").trim() + slideTxt), "speaking");
      readBtn.textContent = "⏹️ 停止朗讀";
    };
  }

  if (!hint.image_url && !hint._imgLoading && hint.visual_prompt) {
    hint._imgLoading = true;
    api("/api/ai/comic-page", {
      method: "POST",
      body: {
        visual_prompt: hint.visual_prompt,
        page_num: qNum,
        scene_mode: "ppt",
        record_kind: lessonId ? "quiz_hint" : "",
        record_id: lessonId || null,
        question_id: String(qid),
        art_style: hint.art_style || curLessonArtStyle(),
      },
    })
      .then((res) => {
        if (!res || !res.image_url) return;
        hint.image_url = res.image_url;
        if (slot.dataset.loaded === "1" && !slot.classList.contains("hidden")) {
          const wrap = slot.querySelector(".comic-book-img-wrap");
          if (wrap) {
            wrap.innerHTML = `<img src="${esc(hint.image_url)}" alt="">`;
            if (window.SimComicBubbles) window.SimComicBubbles.mountBubbles(wrap, hint);
          }
        }
      })
      .catch(() => {})
      .finally(() => { hint._imgLoading = false; });
  }
}

function wireMcHintButtons(questions, lessonId) {
  const qMap = {};
  (questions || []).forEach((q) => {
    if (q && q.id != null) qMap[String(q.id)] = q;
  });
  $$("#learnMc .mc-hint-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const qid = btn.getAttribute("data-hint-qid") || "";
      const qNum = Number(btn.getAttribute("data-hint-qnum") || "1") || 1;
      const qBox = btn.closest(".mc-q");
      const slot = qBox ? qBox.querySelector(".mc-hint-slot") : null;
      if (!slot || !qid) return;

      if (!slot.classList.contains("hidden") && slot.dataset.loaded === "1") {
        stopLessonVoice();
        slot.classList.add("hidden");
        btn.textContent = "🤖 AI 提示";
        return;
      }

      const cacheKey = `${lessonId || "static"}:${qid}:${curLessonArtStyle()}`;
      if (CURRICULUM.quizHints[cacheKey]) {
        btn.textContent = "✨ 收起提示";
        renderQuizHintPptCard(slot, CURRICULUM.quizHints[cacheKey], lessonId, qid, qNum, btn);
        return;
      }

      const qObj = qMap[qid] || {};
      slot.classList.remove("hidden");
      slot.dataset.loaded = "0";
      slot.innerHTML = `<div class="mc-hint-loading">🤖 AI 導師正在為第 ${qNum} 題製作漫畫風解題 PPT（約 2–3 秒）…</div>`;
      btn.disabled = true;
      btn.textContent = "⏳ 生成提示…";
      try {
        const res = await api("/api/me/ai-lesson/quiz/hint", {
          method: "POST",
          body: {
            question_id: qid,
            question_num: qNum,
            lesson_id: lessonId || null,
            stem: qObj.stem || "",
            choices: qObj.choices || [],
            art_style: curLessonArtStyle(),
          },
        });
        if (!res || !res.hint) throw new Error("無法生成 AI 提示");
        CURRICULUM.quizHints[cacheKey] = res.hint;
        btn.disabled = false;
        btn.textContent = "✨ 收起提示";
        renderQuizHintPptCard(slot, res.hint, res.lesson_id || lessonId || null, qid, qNum, btn);
      } catch (err) {
        slot.innerHTML = `<div class="msg err" style="padding:10px">❌ ${esc(err.message || "提示生成失敗")}</div>`;
        btn.disabled = false;
        btn.textContent = "🤖 AI 提示";
      }
    });
  });
}

function renderAiMcForm() {
  const ai = CURRICULUM.aiLesson;
  const quiz = ai.quiz;
  const curLv = Math.max(1, Math.min(3, Number(quiz.current_level || ai.level || 1)));
  const lvPassed = quiz.level_passed || {};
  const lv3Done = !!quiz.lv3_passed || !!lvPassed["3"];
  const prev = quiz.attempt || null;
  const detailsById = {};
  if (prev && Array.isArray(prev.details)) prev.details.forEach((d) => { if (d && d.id) detailsById[d.id] = d; });
  const answersById = (prev && prev.answers) || {};
  const passedCount = ["1", "2", "3"].filter((k) => !!lvPassed[k]).length;
  let html = `<div class="lv-note" style="margin-bottom:10px">🎯 <b>Lv.1 ～ Lv.3 闖關小測（每級 1 題，共 3 題）</b> · 已通關 <b>${passedCount} / 3</b> · 必須答對當前等級題目才可升級</div>`;
  if (lv3Done) {
    html += `<div class="mc-result pass"><b>🏆 恭喜完成 Lv.1 ～ Lv.3 全部闖關！</b><div class="muted" style="margin-top:4px">現在買入 AI 推薦股即可獲得該股 +1% 收益加成（最多計入買入額 USD 100,000，最高 +USD 1,000，限領一次）。</div><div style="margin-top:8px"><button type="button" class="btn primary small" id="aiMcGoRecBtn">👉 前往「推薦／加成」</button></div></div>`;
  }
  let active = false;
  html += `<form id="mcForm">`;
  (quiz.questions || []).forEach((q, idx) => {
    const qLv = Number(q.level || (idx + 1));
    const qLvName = q.level_name || "";
    const isPassed = !!lvPassed[String(qLv)];
    const detail = detailsById[q.id] || null;
    const picked = answersById[q.id] || null;
    if (isPassed) {
      html += `<div class="mc-q correct" data-qid="${esc(q.id)}"><div class="mc-q-head"><h4>✅ Lv.${qLv} ${esc(qLvName)}（已答對）：${esc(q.stem)}</h4></div>`;
      (q.choices || []).forEach((c) => {
        const ck = (picked === c.key || (detail && detail.answer === c.key)) ? "checked" : "";
        html += `<label class="mc-choice"><input type="radio" name="${esc(q.id)}" value="${esc(c.key)}" ${ck} disabled><span><b>${esc(c.key)}.</b> ${esc(c.text)}</span></label>`;
      });
      if (detail && detail.explain) html += `<div class="mc-explain"><b>正確${detail.answer ? "：" + esc(detail.answer) : ""}</b>　${esc(detail.explain)}</div>`;
      html += `</div>`;
      return;
    }
    if (qLv > curLv) {
      html += `<div class="mc-q" style="opacity:.6"><div class="mc-q-head"><h4>🔒 Lv.${qLv} ${esc(qLvName)} — 答對 Lv.${qLv - 1} 後解鎖</h4></div></div>`;
      return;
    }
    const failed = !CURRICULUM.aiQuizRetry && detail && detail.correct === false;
    if (!failed) active = true;
    html += `<div class="mc-q${failed ? " wrong" : ""}" data-qid="${esc(q.id)}"><div class="mc-q-head"><h4>🔥 當前關卡 Lv.${qLv} ${esc(qLvName)}：${esc(q.stem)}</h4><button type="button" class="btn ghost small mc-hint-btn" data-hint-qid="${esc(q.id)}" data-hint-qnum="${qLv}">🤖 AI 提示</button></div>`;
    (q.choices || []).forEach((c) => {
      const ck = (!CURRICULUM.aiQuizRetry && picked === c.key) ? "checked" : "";
      html += `<label class="mc-choice"><input type="radio" name="${esc(q.id)}" value="${esc(c.key)}" ${ck} ${failed ? "disabled" : ""}><span><b>${esc(c.key)}.</b> ${esc(c.text)}</span></label>`;
    });
    html += `<div class="mc-hint-slot hidden" data-hint-slot="${esc(q.id)}"></div>`;
    if (failed) html += `<div class="mc-explain"><b>❌ 答錯，尚未升級（仍為 Lv.${qLv}）</b>　${esc(detail.explain || "請回顧教材後再試。")}<div style="margin-top:8px"><button type="button" class="btn primary small" id="aiMcRetryBtn">🔄 重新作答 Lv.${qLv}</button></div></div>`;
    html += `</div>`;
  });
  if (active) html += `<button class="btn primary" type="submit">提交 Lv.${curLv} 晉級答案</button>`;
  html += `</form>`;
  $("#learnMc").innerHTML = html;
  wireMcHintButtons(quiz.questions || [], ai.id);
  const form = $("#mcForm");
  if (form && active) form.addEventListener("submit", onMcSubmit);
  const retry = $("#aiMcRetryBtn");
  if (retry) retry.onclick = () => { CURRICULUM.aiQuizRetry = true; renderMcForm(); };
  const goRec = $("#aiMcGoRecBtn");
  if (goRec) goRec.onclick = () => showLearnPane("status");
}
function _legacyAiMcForm() {
  const ai = CURRICULUM.aiLesson;
  const quiz = ai.quiz;
  const prev = CURRICULUM.aiQuizRetry ? null : quiz.attempt;
  const hasDetails = !!(prev && Array.isArray(prev.details) && prev.details.length);
  const locked = hasDetails;
  const passScore = quiz.passScore || 2;
  const total = quiz.total || (quiz.questions || []).length || 3;

  let html = `<div class="lv-note" style="margin-bottom:10px">🤖 <b>根據「${esc(ai.title)}」（Lv.${ai.level}）生成的專屬小測</b> · 共 ${total} 題，答對 ≥${passScore} 題即及格</div>`;

  if (prev && prev.score != null) {
    const pass = !!prev.passed;
    html += `<div class="mc-result ${pass ? "pass" : "fail"}">
      <b>${pass ? "及格" : "未及格"}</b>　得分 ${prev.score} / ${prev.total || total}（及格線 ≥${passScore}）
      <div class="muted" style="margin-top:4px">已根據當前 AI 教材交由伺服器批改</div>
      <div style="margin-top:8px;display:flex;gap:8px;flex-wrap:wrap">
        <button type="button" class="btn ghost small" id="aiMcRetryBtn">再答一次</button>
        ${pass ? `<button type="button" class="btn primary small" id="aiMcGoRecBtn">👉 前往「推薦／加成」挑選 1 隻推薦股買入</button>` : ""}
      </div>
    </div>`;
  }

  html += `<form id="mcForm">`;
  (quiz.questions || []).forEach((q, idx) => {
    const detail = hasDetails ? (prev.details.find((d) => d.id === q.id) || {}) : null;
    const picked = prev && prev.answers ? prev.answers[q.id] : null;
    let qCls = "mc-q";
    if (detail) qCls += detail.correct ? " correct" : " wrong";
    html += `<div class="${qCls}" data-qid="${esc(q.id)}">` +
      `<div class="mc-q-head">` +
        `<h4>${idx + 1}. ${esc(q.stem)}</h4>` +
        `<button type="button" class="btn ghost small mc-hint-btn" data-hint-qid="${esc(q.id)}" data-hint-qnum="${idx + 1}" title="AI 導師生成本題漫畫風 PPT 解題提示（不直接劇透答案）">🤖 AI 提示</button>` +
      `</div>`;
    (q.choices || []).forEach((c) => {
      const checked = picked === c.key ? "checked" : "";
      const dis = locked ? "disabled" : "";
      html += `<label class="mc-choice"><input type="radio" name="${esc(q.id)}" value="${esc(c.key)}" ${checked} ${dis}>
        <span><b>${esc(c.key)}.</b> ${esc(c.text)}</span></label>`;
    });
    html += `<div class="mc-hint-slot hidden" data-hint-slot="${esc(q.id)}"></div>`;
    if (detail && (detail.answer || detail.explain)) {
      html += `<div class="mc-explain"><b>正確：${esc(detail.answer || "")}</b>　${esc(detail.explain || "")}</div>`;
    }
    html += `</div>`;
  });

  if (!locked) {
    html += `<button class="btn primary" type="submit">提交本課小測</button>
      <p class="muted small-text" style="margin-top:8px">題目緊扣當前 AI 專屬教材；及格後可結合「推薦／加成」買入推薦股領取 1% 收益加成。</p>`;
  }
  html += `</form>`;
  $("#learnMc").innerHTML = html;
  wireMcHintButtons(quiz.questions || [], ai.id);

  const form = $("#mcForm");
  if (form && !locked) {
    form.addEventListener("submit", onMcSubmit);
  }
  const retry = $("#aiMcRetryBtn");
  if (retry) {
    retry.onclick = () => {
      CURRICULUM.aiQuizRetry = true;
      renderMcForm();
    };
  }
  const goRec = $("#aiMcGoRecBtn");
  if (goRec) {
    goRec.onclick = () => showLearnPane("status");
  }
}

function renderMcForm() {
  if (CURRICULUM.aiLesson && CURRICULUM.aiLesson.quiz && Array.isArray(CURRICULUM.aiLesson.quiz.questions) && CURRICULUM.aiLesson.quiz.questions.length) {
    renderAiMcForm();
    return;
  }
  const mc = CURRICULUM.mc;
  if (!mc) return;
  const prev = currentAttemptView();
  const hasDetails = !!(prev && prev.details && prev.details.length);
  const locked = hasDetails;
  let html = `<div class="lv-note" style="margin-bottom:8px">提示：在「課文」分頁生成 AI 專屬教材或漫畫後，這裡的小測會自動改為緊扣你教材內容的專屬題目。</div>`;

  const drawN = mc.drawCount || mc.total || 7;
  const bankN = mc.bankSize;
  const poolHint = bankN
    ? `每次隨機抽 ${drawN}／題庫 ${bankN}（及格 ≥${mc.passScore || 5}）`
    : `每次隨機抽 ${drawN} 題（及格 ≥${mc.passScore || 5}）`;
  html += `<div class="muted small-text" style="margin-bottom:10px">${poolHint}</div>`;

  if (prev && prev.score != null) {
    const pass = !!prev.passed;
    html += `<div class="mc-result ${pass ? "pass" : "fail"}">
      <b>${pass ? "及格" : "未及格"}</b>　得分 ${prev.score} / ${mc.total || prev.total}（及格線 ≥${mc.passScore || 5}）
      ${prev.at ? `<div class="muted" style="margin-top:4px">提交：${esc(prev.at)}</div>` : ""}
      <div class="muted" style="margin-top:4px">${CURRICULUM.fromApi
        ? "已交伺服器計分"
        : `題目來自公開題庫（抽 ${drawN}${bankN ? "／" + bankN : ""}）；計分需登入後端`}</div>
      <div style="margin-top:8px"><button type="button" class="btn ghost small" id="mcRetryBtn">再答一次</button></div>
    </div>`;
  }

  html += `<form id="mcForm">`;
  (mc.questions || []).forEach((q, idx) => {
    const detail = hasDetails ? (prev.details.find((d) => d.id === q.id) || {}) : null;
    const picked = prev && prev.answers ? prev.answers[q.id] : null;
    let qCls = "mc-q";
    if (detail) qCls += detail.correct ? " correct" : " wrong";
    html += `<div class="${qCls}" data-qid="${esc(q.id)}">` +
      `<div class="mc-q-head">` +
        `<h4>${idx + 1}. ${esc(q.stem)}</h4>` +
        `<button type="button" class="btn ghost small mc-hint-btn" data-hint-qid="${esc(q.id)}" data-hint-qnum="${idx + 1}" title="AI 導師生成本題漫畫風 PPT 解題提示">🤖 AI 提示</button>` +
      `</div>`;
    (q.choices || []).forEach((c) => {
      const checked = picked === c.key ? "checked" : "";
      const dis = locked ? "disabled" : "";
      html += `<label class="mc-choice"><input type="radio" name="${esc(q.id)}" value="${esc(c.key)}" ${checked} ${dis}>
        <span><b>${esc(c.key)}.</b> ${esc(c.text)}</span></label>`;
    });
    html += `<div class="mc-hint-slot hidden" data-hint-slot="${esc(q.id)}"></div>`;
    if (detail && (detail.answer || detail.explain)) {
      html += `<div class="mc-explain"><b>正確：${esc(detail.answer || "")}</b>　${esc(detail.explain || "")}</div>`;
    }
    html += `</div>`;
  });

  if (!locked) {
    html += `<button class="btn primary" type="submit">提交答卷</button>
      <p class="muted small-text" style="margin-top:8px">${CURRICULUM.fromApi
        ? "交卷會寫入伺服器（可重交；排行榜取最佳分）。每次進入會打亂題序。"
        : "公開題庫只有題幹／選項；交卷必須登入，由伺服器對答案。每次「再答一次」會重新抽題。"}</p>`;
  }
  html += `</form>`;
  $("#learnMc").innerHTML = html;
  wireMcHintButtons(mc.questions || [], null);

  const form = $("#mcForm");
  if (form && !locked) {
    form.addEventListener("submit", onMcSubmit);
  }
  const retry = $("#mcRetryBtn");
  if (retry) {
    retry.onclick = async () => {
      CURRICULUM.lastSubmit = null;
      try { localStorage.removeItem(attemptKey()); } catch {}
      // API: re-GET for a fresh server-side draw; static: re-sample from bank
      if (CURRICULUM.fromApi) {
        try {
          await fetchCurriculum();
          renderLesson();
        } catch (err) {
          toast(err.message || "無法重新抽題");
          reshuffleActiveQuestions();
        }
      } else {
        reshuffleActiveQuestions();
      }
      renderMcForm();
      updateSideSummary();
    };
  }
}

async function onMcSubmit(e) {
  e.preventDefault();
  const form = e.target;
  if (CURRICULUM.aiLesson && CURRICULUM.aiLesson.quiz) {
    const quiz = CURRICULUM.aiLesson.quiz;
    const curLv = Math.max(1, Math.min(3, Number(quiz.current_level || CURRICULUM.aiLesson.level || 1)));
    const activeQ = (quiz.questions || []).find((q, i) => Number(q.level || (i + 1)) === curLv);
    if (!activeQ) return;
    const el = form.querySelector(`input[name="${activeQ.id}"]:checked`);
    if (!el) { toast(`請先選擇 Lv.${curLv} 題目的答案`); return; }
    try {
      const res = await api("/api/me/ai-lesson/quiz/submit", { method: "POST", body: { answers: { [activeQ.id]: el.value }, lesson_id: CURRICULUM.aiLesson.id } });
      CURRICULUM.aiQuizRetry = false;
      const newLv = res.current_level || curLv;
      CURRICULUM.aiLesson.level = newLv;
      const info = (CURRICULUM.aiLevels || []).find((x) => x.level === newLv);
      if (info) { CURRICULUM.aiLesson.level_name = info.name; CURRICULUM.aiLesson.level_topic = info.topic; $("#learnWeekBadge").textContent = `Lv.${newLv} ${info.name}・${info.topic}`; }
      quiz.current_level = newLv;
      quiz.level_passed = res.level_passed || quiz.level_passed;
      quiz.lv3_passed = !!res.lv3_passed;
      quiz.attempt = res;
      if (res.recommendations) CURRICULUM.aiRecs = res.recommendations;
      const bar = $("#learnLesson .lv-bar");
      if (bar) bar.outerHTML = renderLevelBar(CURRICULUM.aiLesson, CURRICULUM.aiLevels || []);
      if (res.passed && res.lv3_passed) toast("🏆 答對 Lv.3！買入推薦股可享 +1% 收益加成（上限 $100,000）");
      else if (res.passed) toast(`🎉 答對！已升級至 Lv.${newLv}`);
      else toast(`❌ 答錯了，仍為 Lv.${curLv}，看解析後再試`);
      renderMcForm(); updateSideSummary(); renderUniverseChips();
    } catch (err) { toast(err.message || "提交小測失敗"); }
    return;
  }
  if (false) {
    const quiz = CURRICULUM.aiLesson.quiz;
    const answers = {};
    let missing = 0;
    (quiz.questions || []).forEach((q) => {
      const el = form.querySelector(`input[name="${q.id}"]:checked`);
      if (!el) missing++;
      else answers[q.id] = el.value;
    });
    if (missing) { toast(`仲有 ${missing} 題未答`); return; }
    try {
      const res = await api("/api/me/ai-lesson/quiz/submit", {
        method: "POST",
        body: { answers, lesson_id: CURRICULUM.aiLesson.id },
      });
      CURRICULUM.aiQuizRetry = false;
      CURRICULUM.aiLesson.quiz.attempt = {
        lesson_id: res.lesson_id,
        score: res.score,
        total: res.total,
        passScore: res.passScore,
        passed: res.passed,
        answers: res.answers,
        details: res.details,
        submittedAtIso: res.submittedAtIso,
      };
      if (res.recommendations) CURRICULUM.aiRecs = res.recommendations;
      toast(res.passed ? `及格！${res.score}/${res.total}` : `未及格：${res.score}/${res.total}`);
      renderMcForm();
      updateSideSummary();
      renderUniverseChips();
    } catch (err) {
      toast(err.message || "提交小測失敗");
    }
    return;
  }

  const mc = CURRICULUM.mc;
  const answers = {};
  let missing = 0;
  (mc.questions || []).forEach((q) => {
    const el = form.querySelector(`input[name="${q.id}"]:checked`);
    if (!el) missing++;
    else answers[q.id] = el.value;
  });
  if (missing) { toast(`仲有 ${missing} 題未答`); return; }

  // Always grade on the server — public/static payloads never include answer keys.
  let payload;
  try {
    const res = await api(`/api/curriculum/week/${encodeURIComponent(CURRICULUM.weekId)}/submit`, {
      method: "POST",
      body: { answers },
    });
    payload = {
      weekId: res.weekId || CURRICULUM.weekId,
      score: res.score,
      passed: res.passed,
      total: res.total,
      passScore: res.passScore,
      details: res.details || [],
      answers,
      at: res.submittedAtIso || new Date().toLocaleString("zh-HK", { timeZone: "Asia/Hong_Kong" }),
      source: "api",
    };
    CURRICULUM.fromApi = true;
  } catch (err) {
    toast(err.message || "需要登入後由伺服器計分（題庫答案不再放喺前端）");
    return;
  }

  CURRICULUM.lastSubmit = payload;
  saveLocalAttempt(payload);
  if (CURRICULUM.mc.userStatus) {
    CURRICULUM.mc.userStatus.submitted = true;
    CURRICULUM.mc.userStatus.mcScore = payload.score;
    CURRICULUM.mc.userStatus.mcPassed = payload.passed;
  }
  toast(payload.passed ? `及格！${payload.score}/${payload.total}` : `未及格：${payload.score}/${payload.total}`);
  renderMcForm();
  updateSideSummary();
}

async function fetchCompliance() {
  try {
    return await api("/api/portfolio/compliance");
  } catch {
    return null;
  }
}

function clientCompliance() {
  const uni = new Set(((CURRICULUM.mc && CURRICULUM.mc.universe) || []).map((s) => String(s).toUpperCase()));
  const positions = (state.portfolio && state.portfolio.positions) || [];
  const matched = positions
    .filter((p) => uni.has(String(p.symbol).toUpperCase()) && Number(p.qty) > 0)
    .map((p) => String(p.symbol).toUpperCase());
  const attempt = currentAttemptView();
  return {
    source: "client",
    ok: matched.length >= 1,
    matchedTickers: matched,
    heldDays: null,
    holdDaysRequired: 7,
    mcPassed: !!(attempt && attempt.passed),
    mcScore: attempt ? attempt.score : null,
    canBoost: false,
    boosted: false,
    note: "後端合規 API 稍後接駁／未部署；已持天數暫時未知。",
  };
}

async function renderCompliancePanel() {
  const box = $("#learnStatus");
  box.innerHTML = `<p class="muted">載入 AI 持倉推薦中…</p>`;

  const data = await fetchAiLesson();
  if (data && data.lesson && !lessonBook.isHistorical) CURRICULUM.aiLesson = data.lesson;
  if (data && data.recommendations) CURRICULUM.aiRecs = data.recommendations;
  const recs = CURRICULUM.aiRecs;

  if (!recs || !Array.isArray(recs.items)) {
    box.innerHTML = `<div class="panel" style="margin:0;background:#0b0f14"><p class="msg err">無法載入 AI 持倉推薦，請先確認登入狀態。</p></div>`;
    return;
  }

  const items = recs.items || [];
  const quizOk = !!recs.quiz_passed;
  const buyOk = !!recs.completed_buy;
  const canBoost = !!recs.can_boost;
  const claimed = !!recs.boost_claimed;
  const boughtList = (recs.bought_symbols || []).join(" · ");

  const cardsHtml = items.map((it) => {
    const sym = it.symbol;
    const priceTxt = it.price != null ? `USD ${Number(it.price).toFixed(2)}` : "報價載入中";
    const statusBadge = it.bought_status === "FILLED"
      ? `<span class="comp-ok">✅ 已買入成交</span>`
      : (it.bought_status === "PENDING"
        ? `<span class="comp-ok">✅ 已掛買單排隊</span>`
        : `<span class="muted">待選購</span>`);
    return `
      <div class="rec-card ${it.bought ? "bought" : ""}" data-rec-sym="${esc(sym)}">
        <div class="rec-card-head">
          <div><b>${esc(sym)}</b> <span class="muted">${esc(it.name || sym)}</span></div>
          <span class="rec-sector">${esc(it.sector || "美股精選")}</span>
        </div>
        <div class="rec-price"><span>參考價：<b>${esc(priceTxt)}</b></span>${statusBadge}</div>
        <p class="rec-reason">${esc(it.reason || "")}</p>
        <div class="rec-buy-row">
          <input type="number" class="rec-qty-input" min="1" step="1" value="1" aria-label="${esc(sym)} 買入股數">
          <button type="button" class="btn primary small rec-quick-buy" data-buy-sym="${esc(sym)}">⚡ 一鍵買入</button>
          <button type="button" class="btn ghost small" data-learn-sym="${esc(sym)}">📈 去交易頁</button>
        </div>
      </div>`;
  }).join("");

  box.innerHTML = `
    <div class="panel" style="margin:0;background:#0b0f14">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:8px">
        <h3 style="margin:0">🎯 AI 持倉分析與推薦選股（3 選 1）</h3>
        <button type="button" class="btn ghost small" id="recRefreshBtn">🔄 重新分析持倉推薦 3 股</button>
      </div>
      <div class="lv-note" style="margin-bottom:10px">${esc(recs.portfolio_summary || "AI 已根據你目前的持倉結構挑選出 3 隻互補美股。")}</div>

      <div class="comp-row">
        <span>1. 本課小測（${recs.quiz_score != null ? `${recs.quiz_score}/${recs.quiz_total}` : "未提交"}）</span>
        <span class="${quizOk ? "comp-ok" : "comp-no"}">${quizOk ? "✅ 已及格" : `未及格 <button type="button" class="btn ghost small" id="recGoQuizBtn" style="margin-left:6px">去作答小測</button>`}</span>
      </div>
      <div class="comp-row">
        <span>2. 推薦股實戰買入（3 隻內買入 ≥ 1 隻）</span>
        <span class="${buyOk ? "comp-ok" : "comp-no"}">${buyOk ? `✅ 已完成：${esc(boughtList)}` : "⏳ 請從下方 3 隻推薦股買入至少 1 隻"}</span>
      </div>

      <div class="rec-cards-grid">${cardsHtml}</div>

      <div style="margin-top:14px;display:flex;gap:10px;align-items:center;flex-wrap:wrap">
        ${claimed
          ? `<button type="button" class="btn primary" id="recNextRoundBtn">➡️ 本級已領取 1% 加成！根據最新持倉生成下一組 3 隻推薦股</button>`
          : `<button type="button" class="btn primary" id="boostBtn" ${canBoost ? "" : "disabled"}>🎁 領取 Lv.${esc(String(recs.boost_level || 0))} 1% 收益加成並更新下一組推薦</button>`
        }
        <p class="muted small-text" id="boostHint" style="margin:0"></p>
      </div>
    </div>`;

  const hint = $("#boostHint");
  if (claimed) {
    if (hint) hint.textContent = buyOk ? "太棒了！你已買入本輪推薦股，點擊左側按鈕可立即獲得最新 3 隻選股推薦。" : "本等級加成已領取，從上方推薦股買入 1 隻即可刷新下一輪推薦。";
    const nextBtn = $("#recNextRoundBtn");
    if (nextBtn) nextBtn.onclick = refreshAiRecommendationsUi;
  } else if (canBoost) {
    if (hint) hint.textContent = "已達標！領取總權益 1% USD 現金加成後，系統會根據你的新持倉推薦下一組 3 隻股票。";
    const b = $("#boostBtn");
    if (b) b.onclick = applyBoost;
  } else {
    const bits = [];
    if (!quizOk) bits.push("先完成本課小測及格");
    if (!buyOk) bits.push("從上方 3 隻推薦股買入 1 隻");
    if (hint) hint.textContent = "尚未達標：" + bits.join(" + ") + "。";
  }

  const goQuiz = $("#recGoQuizBtn");
  if (goQuiz) goQuiz.onclick = () => showLearnPane("mc");

  const refBtn = $("#recRefreshBtn");
  if (refBtn) refBtn.onclick = refreshAiRecommendationsUi;

  $$(".rec-quick-buy", box).forEach((btn) => {
    btn.addEventListener("click", async () => {
      const sym = btn.getAttribute("data-buy-sym");
      const card = btn.closest(".rec-card");
      const qtyInput = card ? card.querySelector(".rec-qty-input") : null;
      const qty = Math.max(1, parseInt((qtyInput && qtyInput.value) || "1", 10) || 1);
      btn.disabled = true;
      btn.textContent = "⏳ 下單中…";
      try {
        const res = await api("/api/me/ai-lesson/quick-buy", {
          method: "POST",
          body: { symbol: sym, qty },
        });
        if (res && res.recommendations) CURRICULUM.aiRecs = res.recommendations;
        const st = res && res.order && res.order.status;
        toast(st === "FILLED" ? `已買入 ${qty} 股 ${sym}！` : `已為 ${sym} 掛出限價買單（${qty} 股）！`);
        if (typeof refreshAccount === "function") await refreshAccount();
        await renderCompliancePanel();
      } catch (err) {
        toast(err.message || "下單失敗");
        btn.disabled = false;
        btn.textContent = "⚡ 一鍵買入";
      }
    });
  });

  updateSideSummary();
  renderUniverseChips();
}

async function refreshAiRecommendationsUi() {
  const btns = [$("#recRefreshBtn"), $("#recNextRoundBtn")].filter(Boolean);
  btns.forEach((b) => { b.disabled = true; b.textContent = "🤖 AI 分析持倉中…"; });
  try {
    const res = await api("/api/me/ai-lesson/recommend", { method: "POST" });
    if (res && res.recommendations) CURRICULUM.aiRecs = res.recommendations;
    toast("已根據最新持倉更新 3 隻推薦股票！");
  } catch (e) {
    toast(e.message || "更新推薦失敗");
  }
  await renderCompliancePanel();
}

async function applyBoost() {
  const btn = $("#boostBtn");
  if (btn) btn.disabled = true;
  try {
    const res = await api("/api/me/ai-lesson/boost", { method: "POST" });
    if (res && res.recommendations) CURRICULUM.aiRecs = res.recommendations;
    toast(`加成成功：+USD ${Number(res.amount).toLocaleString("en-US", { maximumFractionDigits: 2 })}，已為你生成下一組 3 隻推薦股！`);
    if (typeof refreshAccount === "function") await refreshAccount();
    await renderCompliancePanel();
  } catch (e) {
    toast(e.message);
    await renderCompliancePanel();
  }
}

function updateSideSummary(comp, attempt) {
  const el = $("#learnSideSummary");
  if (!el) return;
  const recs = CURRICULUM.aiRecs;
  if (recs) {
    const quizOk = !!recs.quiz_passed;
    const scoreTxt = recs.quiz_score != null ? ` ${recs.quiz_score}/${recs.quiz_total}` : "";
    const bought = (recs.bought_symbols || []).join(", ") || "尚未買入";
    el.innerHTML = `
      <div><b>本課小測</b>：${quizOk ? `<span class="comp-ok">已及格${scoreTxt}</span>` : `<span class="comp-no">${recs.quiz_score != null ? `未及格${scoreTxt}` : "未提交"}</span>`}</div>
      <div><b>推薦 3 選 1</b>：${recs.completed_buy ? `<span class="comp-ok">已買入 ${esc(bought)}</span>` : `<span class="comp-no">未買入</span>`}</div>
      <div><b>本級加成</b>：${recs.boost_claimed ? `<span class="comp-ok">已領取</span>` : (recs.can_boost ? `<span class="comp-ok">可領取 1%！</span>` : `<span class="muted">未達標</span>`)}</div>
      <div class="muted" style="margin-top:6px">任務 = 小測及格 + 從推薦 3 股買入 1 隻</div>`;
    return;
  }
  attempt = attempt || currentAttemptView();
  const mcPass = comp && comp.mcPassed != null ? !!comp.mcPassed : !!(attempt && attempt.passed);
  const score = comp && comp.mcScore != null ? comp.mcScore : (attempt && attempt.score);
  const held = ((comp && comp.matchedTickers) || []).join(", ") || "無";
  el.innerHTML = `
    <div><b>小測</b>：${mcPass ? `<span class="comp-ok">及格${score != null ? ` ${score}` : ""}</span>` : `<span class="comp-no">${score != null ? "未及格" : "未提交"}</span>`}</div>
    <div><b>推薦買入</b>：${esc(held)}</div>`;
}

async function loadLearnTab() {
  try {
    if (typeof refreshAccount === "function" && state.user) {
      try { await refreshAccount(); } catch {}
    }
    await fetchCurriculum();
    if (!CURRICULUM.lastSubmit) {
      const local = loadLocalAttempt();
      if (local && local.details) CURRICULUM.lastSubmit = local;
    }
    await renderLesson();
    if (window._pendingSavedLesson) {
      const pending = window._pendingSavedLesson;
      window._pendingSavedLesson = null;
      window.openSavedAiLesson(pending);
      return;
    }
    renderMcForm();
    showLearnPane(CURRICULUM.pane || "lesson");
    updateSideSummary();
    if (CURRICULUM.pane === "status") renderCompliancePanel();
  } catch (e) {
    $("#learnLesson").innerHTML = `<p class="msg err">載入失敗：${esc(e.message)}</p>`;
    toast(e.message);
  }
}

function wireCurriculum() {
  const sub = $("#learnSubtabs");
  if (sub) {
    sub.addEventListener("click", (e) => {
      const b = e.target.closest("button[data-learn]");
      if (!b) return;
      showLearnPane(b.dataset.learn);
    });
  }
  const topFs = $("#learnTopFsBtn");
  if (topFs) {
    topFs.addEventListener("click", () => {
      if (CURRICULUM.pane !== "lesson") showLearnPane("lesson");
      if (!$("#lessonMangaWrap")) {
        toast("請先生成或打開一期 AI 漫畫教材");
        return;
      }
      toggleLessonFullscreen();
    });
  }
  document.addEventListener("keydown", (e) => {
    const learnTab = $("#tab-learn");
    if (!learnTab || learnTab.classList.contains("hidden") || CURRICULUM.pane !== "lesson") return;
    if (!lessonBook.pages.length) return;
    const tag = (e.target && e.target.tagName) || "";
    if (tag === "INPUT" || tag === "TEXTAREA") return;
    if (e.key === "Escape" && lessonBook.fullscreen) {
      toggleLessonFullscreen(false);
    } else if (e.key === "ArrowRight" && lessonBook.index + 1 < lessonBook.pages.length) {
      stopLessonVoice();
      renderLessonMangaPage(lessonBook.index + 1, "next");
    } else if (e.key === "ArrowLeft" && lessonBook.index > 0) {
      stopLessonVoice();
      renderLessonMangaPage(lessonBook.index - 1, "prev");
    }
  });
  document.body.addEventListener("click", (e) => {
    const chip = e.target.closest("[data-learn-sym]");
    if (!chip) return;
    const sym = chip.getAttribute("data-learn-sym");
    if (!sym) return;
    location.hash = "#trade";
    if (typeof loadSymbol === "function") loadSymbol(sym);
    window.scrollTo({ top: 0, behavior: "smooth" });
  });
}

wireCurriculum();
if (location.hash === "#learn" || location.pathname === "/learn") {
  loadLearnTab();
}
