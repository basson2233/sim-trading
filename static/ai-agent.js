"use strict";
/**
 * Shared AI Advisor Controller for sim-trading
 * - Static young HK relationship manager portrait when idle; ONLY mouth animates while speaking
 * - Voice input captures to a confirmation bar FIRST (never auto-sends without user confirmation)
 * - Supports full-screen immersive game-like mode (hotkey F / Esc to exit, zero keyboard required)
 */
(function (global) {
  const LABELS = {
    welcome: "歡迎光臨 · 靜態待命",
    idle: "在線待命",
    listening: "🎙️ 正在聆聽語音…",
    analyzing: "正在為您處理投資指令…",
    speaking: "正在語音回覆中",
    warning: "⚠️ 風控警示提醒",
  };

  const LIP_SEQUENCE = ["talk1", "talk2", "talk1", "idle", "talk2", "talk1"];

  const DEFAULT_COMIC_URL = "/static/images/advisor/shinkai_base.png";
  const REMOVED_AVATARS = new Set([
    "/static/images/advisor/comic_default.jpg",
    "/static/images/advisor/comic_hk.jpg",
    "/static/images/advisor/comic_male.jpg",
    "/static/images/advisor/idle.jpg",
  ]);

  function getSavedAvatarUrl() {
    try {
      const saved = localStorage.getItem("simComicAvatarUrl");
      if (!saved || REMOVED_AVATARS.has(saved)) {
        localStorage.removeItem("simComicAvatarUrl");
        return DEFAULT_COMIC_URL;
      }
      return saved;
    } catch {
      return DEFAULT_COMIC_URL;
    }
  }

  function getSavedAvatarGender() {
    try {
      return localStorage.getItem("simComicGender") || "female";
    } catch {
      return "female";
    }
  }

  function getSavedArtStyle() {
    try {
      return (localStorage.getItem("simCustomArtStyle") || "").trim().slice(0, 60);
    } catch {
      return "";
    }
  }

  function syncArtStyleUi(val) {
    const clean = String(val != null ? val : getSavedArtStyle()).trim().slice(0, 60);
    document.querySelectorAll(".art-style-input").forEach((el) => {
      if (el.value !== clean) el.value = clean;
    });
    document.querySelectorAll(".art-style-chip").forEach((btn) => {
      const chipStyle = String(btn.getAttribute("data-art-style") || "").trim();
      btn.classList.toggle("on", chipStyle === clean);
    });
  }

  function setSavedArtStyle(val) {
    const clean = String(val || "").trim().slice(0, 60);
    try {
      if (clean) localStorage.setItem("simCustomArtStyle", clean);
      else localStorage.removeItem("simCustomArtStyle");
    } catch {}
    syncArtStyleUi(clean);
    return clean;
  }

  global.getSimArtStyle = getSavedArtStyle;
  global.setSimArtStyle = setSavedArtStyle;
  global.syncSimArtStyleUi = syncArtStyleUi;

  if (typeof document !== "undefined") {
    document.addEventListener("input", (e) => {
      const inp = e.target && e.target.closest && e.target.closest(".art-style-input");
      if (!inp) return;
      setSavedArtStyle(inp.value);
    });
    document.addEventListener("click", (e) => {
      const chip = e.target && e.target.closest && e.target.closest(".art-style-chip");
      if (!chip) return;
      setSavedArtStyle(chip.getAttribute("data-art-style") || "");
    });
    document.addEventListener("DOMContentLoaded", () => syncArtStyleUi());
  }

  const SPEAKER_PREFIX_RE = /^\s*(?:主角|學生|学生|大學生|大学生|同學|同学|小陳|小陈|我|導師|导师|老師|老师|學姐|学姐|理財師|理财师|客戶經理|客户经理|旁白|Evelyn)\s*(?:[（(][^）)]*[）)])?\s*[：:]\s*/i;
  const PAREN_NOTE_RE = /[（(]([^）)]{1,80})[）)]/g;
  const BRACKET_NOTE_RE = /[【\[][^】\]]{1,50}[】\]]/g;
  const TICKER_OR_NUM_RE = /^[A-Z0-9.%+\-\s]{1,12}$/;

  function cleanBubbleLocation(raw) {
    return String(raw || "")
      .replace(PAREN_NOTE_RE, "")
      .replace(BRACKET_NOTE_RE, "")
      .replace(/\s{2,}/g, " ")
      .replace(/^[\s··,，、：:-—]+|[\s··,，、：:-—]+$/g, "")
      .slice(0, 16);
  }

  function cleanBubbleText(raw) {
    let s = String(raw || "").trim().replace(SPEAKER_PREFIX_RE, "");
    s = s.replace(PAREN_NOTE_RE, (full, inner) => (TICKER_OR_NUM_RE.test(String(inner || "").trim()) ? full : ""));
    s = s.replace(BRACKET_NOTE_RE, "");
    s = s.replace(/^[「『“"' ]+|[」』”"' ]+$/g, "").replace(/\s{2,}/g, " ").trim();
    return s;
  }

  function splitShortClauses(text, maxLen) {
    const cap = maxLen || 22;
    const clean = cleanBubbleText(text);
    if (!clean) return [];
    if (clean.length <= cap) return [clean];
    const sentences = clean.split(/(?<=[。！？!?；;…])\s*/).map((x) => x.trim()).filter(Boolean);
    const out = [];
    for (const part of sentences) {
      if (part.length <= cap) {
        out.push(part);
        continue;
      }
      const subs = part.split(/(?<=[，,——])\s*/).map((x) => x.trim()).filter(Boolean);
      let buf = "";
      for (const piece of subs) {
        if (!buf) buf = piece;
        else if (buf.length + piece.length <= cap) buf += piece;
        else { out.push(buf.replace(/[，,]+$/, "")); buf = piece; }
      }
      if (buf) out.push(buf.replace(/[，,]+$/, ""));
    }
    const final = [];
    for (let c of out) {
      while (c.length > cap) {
        final.push(c.slice(0, cap));
        c = c.slice(cap).trim();
      }
      if (c) final.push(c);
    }
    return final.slice(0, 3);
  }

  function extractBubbles(pageOrPanel) {
    if (!pageOrPanel) return [];
    const defaultSp = pageOrPanel.mode === "ppt" ? "mentor" : "student";
    const out = [];
    if (Array.isArray(pageOrPanel.bubbles) && pageOrPanel.bubbles.length) {
      for (const item of pageOrPanel.bubbles) {
        const sp = (item && typeof item === "object" && (item.speaker === "student" || item.speaker === "mentor"))
          ? item.speaker
          : defaultSp;
        const txt = (item && typeof item === "object") ? (item.text || item.line || "") : String(item || "");
        for (const chunk of splitShortClauses(txt, 22)) {
          out.push({speaker: sp, text: chunk});
          if (out.length >= 3) break;
        }
        if (out.length >= 3) break;
      }
    }
    if (!out.length) {
      const fb = pageOrPanel.dialogue || pageOrPanel.caption || "";
      for (const chunk of splitShortClauses(fb, 22)) {
        out.push({speaker: defaultSp, text: chunk});
        if (out.length >= 3) break;
      }
    }
    return out.slice(0, 3);
  }

  function makeBubbleDraggable(el, container, onSave) {
    if (!el || !container) return;
    let dragging = false;
    let startX = 0, startY = 0, origLeft = 0, origTop = 0;

    el.addEventListener("pointerdown", (e) => {
      if (e.button !== undefined && e.button !== 0 && e.pointerType === "mouse") return;
      e.stopPropagation();
      e.preventDefault();
      dragging = true;
      startX = e.clientX;
      startY = e.clientY;
      origLeft = el.offsetLeft;
      origTop = el.offsetTop;
      el.classList.add("dragging");
      try { el.setPointerCapture(e.pointerId); } catch {}
    });

    el.addEventListener("pointermove", (e) => {
      if (!dragging) return;
      e.stopPropagation();
      const rect = container.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      const maxX = Math.max(12, rect.width - el.offsetWidth - 6);
      const maxY = Math.max(12, rect.height - el.offsetHeight - 6);
      const nx = Math.max(6, Math.min(maxX, origLeft + (e.clientX - startX)));
      const ny = Math.max(6, Math.min(maxY, origTop + (e.clientY - startY)));
      const leftPct = Math.round((nx / rect.width) * 1000) / 10;
      const topPct = Math.round((ny / rect.height) * 1000) / 10;
      el.style.left = leftPct + "%";
      el.style.top = topPct + "%";
      el.style.right = "auto";
      el.style.bottom = "auto";
      el.style.transform = "none";
      if (onSave) onSave({left: leftPct, top: topPct});
    });

    const endDrag = (e) => {
      if (!dragging) return;
      dragging = false;
      el.classList.remove("dragging");
      try { el.releasePointerCapture(e.pointerId); } catch {}
    };
    el.addEventListener("pointerup", endDrag);
    el.addEventListener("pointercancel", endDrag);
  }

  const DEFAULT_BUBBLE_SLOTS = [
    {left: 4, top: 8},
    {left: 56, top: 14},
    {left: 52, top: 68},
  ];

  function mountDraggableBubbles(imgWrapEl, pageObj) {
    if (!imgWrapEl || !pageObj) return;
    const bubbles = extractBubbles(pageObj);
    if (!bubbles.length) return;
    if (!pageObj._bubblePos) pageObj._bubblePos = {};
    const single = bubbles.length === 1;
    bubbles.forEach((b, idx) => {
      const el = document.createElement("div");
      el.className = `comic-book-speech speaker-${b.speaker === "student" ? "student" : "mentor"}`;
      el.title = "按住可自由拖動對話泡泡位置";
      if (bubbles.length > 1) {
        const num = document.createElement("span");
        num.className = "bubble-seq";
        num.textContent = String(idx + 1);
        el.appendChild(num);
      }
      const txtSpan = document.createElement("span");
      txtSpan.textContent = b.text;
      el.appendChild(txtSpan);

      const saved = pageObj._bubblePos[idx];
      const def = saved || (single ? {left: 54, top: 68} : (DEFAULT_BUBBLE_SLOTS[idx] || {left: 8, top: 12}));
      el.style.left = def.left + "%";
      el.style.top = def.top + "%";
      el.style.right = "auto";
      el.style.bottom = "auto";
      makeBubbleDraggable(el, imgWrapEl, (pos) => { pageObj._bubblePos[idx] = pos; });
      imgWrapEl.appendChild(el);
    });
  }

  global.SimComicBubbles = {
    cleanText: cleanBubbleText,
    cleanLocation: cleanBubbleLocation,
    extractBubbles,
    makeDraggable: makeBubbleDraggable,
    mountBubbles: mountDraggableBubbles,
  };

  function mountAvatarFrames(stageEl, initialUrl) {
    if (!stageEl) return null;
    const src = initialUrl || DEFAULT_COMIC_URL;
    stageEl.innerHTML =
      `<img class="avatar-frame active" data-frame="idle" src="${src}" alt="AI 漫畫客戶經理">` +
      `<img class="avatar-frame" data-frame="talk1" src="/static/images/advisor/talk1.jpg" alt="">` +
      `<img class="avatar-frame" data-frame="talk2" src="/static/images/advisor/talk2.jpg" alt="">` +
      `<div class="comic-bubble hidden" data-comic-bubble title="按住可拖動氣泡位置"></div>` +
      `<div class="comic-tablet-card hidden" data-comic-card></div>`;
    const bubble = stageEl.querySelector('[data-comic-bubble]');
    makeBubbleDraggable(bubble, stageEl);
    return {
      stageEl,
      idle: stageEl.querySelector('[data-frame="idle"]'),
      talk1: stageEl.querySelector('[data-frame="talk1"]'),
      talk2: stageEl.querySelector('[data-frame="talk2"]'),
      bubble,
      card: stageEl.querySelector('[data-comic-card]'),
    };
  }

  function createAiAdvisorController(opts) {
    let currentAvatarUrl = getSavedAvatarUrl();
    let currentGender = getSavedAvatarGender();
    const stages = (opts.stageEls || []).map((el) => mountAvatarFrames(el, currentAvatarUrl)).filter(Boolean);
    const badgeEls = (opts.badgeEls || []).filter(Boolean);
    const chatEl = opts.chatEl;
    const subtitleEl = opts.subtitleEl;
    const formEls = (opts.formEls || (opts.formEl ? [opts.formEl] : [])).filter(Boolean);
    const inputEls = (opts.inputEls || (opts.inputEl ? [opts.inputEl] : [])).filter(Boolean);
    const micBtnEls = (opts.micBtnEls || []).filter(Boolean);
    const muteBtnEls = (opts.muteBtnEls || []).filter(Boolean);
    const stopBtnEls = (opts.stopBtnEls || []).filter(Boolean);
    const confirmWrapEls = (opts.confirmWrapEls || []).filter(Boolean);
    const confirmTextEls = (opts.confirmTextEls || []).filter(Boolean);
    const confirmSendEls = (opts.confirmSendEls || []).filter(Boolean);
    const confirmRetryEls = (opts.confirmRetryEls || []).filter(Boolean);
    const confirmCancelEls = (opts.confirmCancelEls || []).filter(Boolean);
    const onSend = opts.onSend;

    let currentAction = "idle";
    let muted = !!opts.defaultMuted;
    let listening = false;
    let recognition = null;
    let lipTimer = null;
    let fallbackSpeakTimer = null;
    let lipStep = 0;
    let pendingVoiceDraft = "";
    let activeAudio = null;
    let activeAudioUrl = null;
    let ttsAbort = null;
    let speakSeq = 0;
    let speakingNow = false;
    const speakStateListeners = [];
    let mossAvailable = null; // null = check once on first speak or via /api/ai/status

    function setSpeakingNow(active) {
      const next = !!active;
      if (speakingNow === next) return;
      speakingNow = next;
      stopBtnEls.forEach((btn) => btn.classList.toggle("hidden", !speakingNow));
      speakStateListeners.forEach((fn) => {
        try { fn(speakingNow); } catch {}
      });
    }

    stopBtnEls.forEach((btn) => {
      btn.classList.add("hidden");
      btn.addEventListener("click", () => stopSpeak());
    });

    function isRealisticAvatar() {
      return currentAvatarUrl === "/static/images/advisor/idle.jpg";
    }

    function getCharacter() {
      try { return localStorage.getItem("simComicCharacter") || ""; } catch { return ""; }
    }
    function setCharacter(desc) {
      try {
        if (desc) localStorage.setItem("simComicCharacter", desc);
        else localStorage.removeItem("simComicCharacter");
      } catch {}
    }

    function setAvatarUrl(url, label, gender) {
      if (!url) return;
      currentAvatarUrl = url;
      if (gender === "male" || gender === "female") {
        currentGender = gender;
        try { localStorage.setItem("simComicGender", currentGender); } catch {}
      }
      try { localStorage.setItem("simComicAvatarUrl", url); } catch {}
      stages.forEach((s) => {
        if (!s || !s.idle) return;
        s.idle.classList.add("swap-fade");
        s.idle.src = url;
        s.idle.onload = () => s.idle.classList.remove("swap-fade");
        setTimeout(() => s.idle.classList.remove("swap-fade"), 450);
      });
      if (label) {
        badgeEls.forEach((el) => { el.textContent = "🎨 " + label; });
      }
    }

    function setComicBubble(text, isWarning) {
      const clean = cleanBubbleText(text);
      const shortTxt = clean.length > 26 ? clean.slice(0, 25) + "…" : clean;
      stages.forEach((s) => {
        if (!s || !s.bubble) return;
        if (!shortTxt) {
          s.bubble.classList.add("hidden");
          return;
        }
        s.bubble.textContent = shortTxt;
        s.bubble.classList.toggle("warn", !!isWarning);
        s.bubble.classList.remove("hidden");
      });
    }

    function setTabletCard(card) {
      stages.forEach((s) => {
        if (!s || !s.card) return;
        if (!card || !card.title) {
          s.card.classList.add("hidden");
          return;
        }
        s.card.innerHTML = `<div class="comic-card-title"></div><div class="comic-card-val"></div>`;
        s.card.querySelector(".comic-card-title").textContent = card.title;
        s.card.querySelector(".comic-card-val").textContent = card.value || "";
        s.card.classList.remove("hidden");
      });
    }

    let sceneReqSeq = 0;
    function applyDynamicScene(scenePrompt) {
      const sp = String(scenePrompt || "").trim();
      if (!sp) return;
      const mySeq = ++sceneReqSeq;
      fetch("/api/ai/scene/generate", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({scene_prompt: sp, gender: currentGender, exclude_url: currentAvatarUrl, character: getCharacter(), art_style: getSavedArtStyle()}),
      })
        .then((r) => r.ok ? r.json() : null)
        .then((d) => {
          if (mySeq !== sceneReqSeq || !d || !d.image_url) return;
          setAvatarUrl(d.image_url, null, d.gender || currentGender);
        })
        .catch(() => {});
    }

    function showFrame(frameName) {
      stages.forEach((s) => {
        if (!s) return;
        if (!isRealisticAvatar()) {
          s.idle.classList.add("active");
          s.talk1.classList.remove("active");
          s.talk2.classList.remove("active");
          return;
        }
        s.idle.classList.toggle("active", frameName === "idle");
        s.talk1.classList.toggle("active", frameName === "talk1");
        s.talk2.classList.toggle("active", frameName === "talk2");
      });
    }

    function startLipSync() {
      stopLipSync();
      if (!isRealisticAvatar()) {
        stages.forEach((s) => s && s.idle && s.idle.classList.add("comic-speaking"));
        return;
      }
      lipStep = 0;
      lipTimer = setInterval(() => {
        const frame = LIP_SEQUENCE[lipStep % LIP_SEQUENCE.length];
        lipStep += 1;
        showFrame(frame);
      }, 115);
    }

    function stopLipSync() {
      if (lipTimer) {
        clearInterval(lipTimer);
        lipTimer = null;
      }
      if (fallbackSpeakTimer) {
        clearTimeout(fallbackSpeakTimer);
        fallbackSpeakTimer = null;
      }
      stages.forEach((s) => s && s.idle && s.idle.classList.remove("comic-speaking"));
      showFrame("idle");
    }

    function setAction(action) {
      currentAction = LABELS[action] ? action : "idle";
      badgeEls.forEach((el) => {
        el.textContent = LABELS[currentAction];
        el.className = "ai-action-badge " + currentAction;
      });
      if (currentAction !== "speaking" && currentAction !== "warning") {
        stopLipSync();
      }
    }

    function setFieldText(el, val) {
      if (!el) return;
      if ("value" in el && (el.tagName === "INPUT" || el.tagName === "TEXTAREA")) {
        if (el.value !== val) el.value = val;
      } else {
        el.textContent = val;
      }
    }

    function getFieldText(el) {
      if (!el) return "";
      if ("value" in el && (el.tagName === "INPUT" || el.tagName === "TEXTAREA")) {
        return (el.value || "").trim();
      }
      return (el.textContent || "").trim();
    }

    function setPendingDraft(text, sourceEl) {
      pendingVoiceDraft = (text || "").trim();
      confirmTextEls.forEach((el) => {
        if (el !== sourceEl) setFieldText(el, pendingVoiceDraft);
      });
      confirmWrapEls.forEach((el) => {
        el.classList.toggle("hidden", !pendingVoiceDraft);
      });
      inputEls.forEach((el) => {
        if (el !== sourceEl && (pendingVoiceDraft || sourceEl)) {
          setFieldText(el, pendingVoiceDraft);
        }
      });
    }

    function clearPendingDraft() {
      pendingVoiceDraft = "";
      confirmTextEls.forEach((el) => setFieldText(el, ""));
      confirmWrapEls.forEach((el) => { el.classList.add("hidden"); });
      inputEls.forEach((el) => setFieldText(el, ""));
    }

    function appendMessage(role, text, isWarning) {
      if (chatEl) {
        const div = document.createElement("div");
        div.className = "ai-msg " + role + (isWarning ? " warn" : "");
        div.textContent = text;
        chatEl.appendChild(div);
        chatEl.scrollTop = chatEl.scrollHeight;
      }
      if (role === "assistant") {
        setComicBubble(text, isWarning);
      }
      if (role === "assistant" && subtitleEl) {
        subtitleEl.textContent = text;
        subtitleEl.classList.toggle("warn", !!isWarning);
      }
    }

    function clearMessages() {
      if (chatEl) chatEl.innerHTML = "";
    }

    function stopSpeak() {
      speakSeq += 1;
      setSpeakingNow(false);
      stopLipSync();
      if (ttsAbort) {
        try { ttsAbort.abort(); } catch {}
        ttsAbort = null;
      }
      if (activeAudio) {
        try {
          activeAudio.onplay = null;
          activeAudio.onended = null;
          activeAudio.onerror = null;
          activeAudio.pause();
          activeAudio.removeAttribute("src");
          activeAudio.load();
        } catch {}
        activeAudio = null;
      }
      if (activeAudioUrl) {
        try { URL.revokeObjectURL(activeAudioUrl); } catch {}
        activeAudioUrl = null;
      }
      if ("speechSynthesis" in window) {
        try { window.speechSynthesis.cancel(); } catch {}
      }
      if (!listening) setAction("idle");
    }

    function speakWebSpeechFallback(clean, speakAction, estDurationMs) {
      if (!("speechSynthesis" in window)) {
        setAction(speakAction);
        startLipSync();
        fallbackSpeakTimer = setTimeout(() => {
          stopLipSync();
          if (!listening) setAction("idle");
        }, Math.min(estDurationMs, 2600));
        return;
      }
      try {
        const utt = new SpeechSynthesisUtterance(clean);
        const voices = window.speechSynthesis.getVoices();
        const zh = voices.find((v) => v.lang.toLowerCase().includes("zh-hk")) ||
          voices.find((v) => v.lang.toLowerCase().includes("zh-tw")) ||
          voices.find((v) => v.lang.toLowerCase().includes("zh"));
        if (zh) utt.voice = zh;
        utt.lang = (zh && zh.lang) || "zh-CN";
        utt.rate = 1.06;
        utt.pitch = 1.06;

        let started = false;
        utt.onstart = () => {
          started = true;
          setAction(speakAction);
          startLipSync();
        };
        utt.onend = () => {
          stopLipSync();
          setSpeakingNow(false);
          if (!listening) setAction("idle");
        };
        utt.onerror = () => {
          stopLipSync();
          setSpeakingNow(false);
          if (!listening) setAction("idle");
        };

        window.speechSynthesis.speak(utt);

        fallbackSpeakTimer = setTimeout(() => {
          if (!started) {
            setAction(speakAction);
            startLipSync();
            fallbackSpeakTimer = setTimeout(() => {
              stopLipSync();
              if (!listening) setAction("idle");
            }, Math.min(estDurationMs, 2600));
          }
        }, 350);
      } catch {
        stopLipSync();
        if (!listening) setAction("idle");
      }
    }

    const THINKING_CUES = [
      "嗯…让我想一下哦…",
      "等我看看最新数据…",
      "好的，我帮你查一下…",
      "稍等我一下下哦…",
    ];

    function setThinkingCue() {
      stopSpeak();
      setAction("analyzing");
      const cue = THINKING_CUES[Math.floor(Math.random() * THINKING_CUES.length)];
      setComicBubble(cue, false);
      if (subtitleEl) {
        subtitleEl.textContent = cue;
        subtitleEl.classList.remove("warn");
      }
    }

    function speakSingleBeatPromise(text, speakAction, mySeq) {
      return new Promise((resolve) => {
        const clean = String(text || "").replace(/[*_`#⚠️❌✅]/g, " ").trim().slice(0, 260);
        if (!clean || mySeq !== speakSeq) { resolve(); return; }
        const estDurationMs = Math.max(1500, Math.min(6000, clean.length * 165));
        if (muted) {
          setAction(speakAction);
          startLipSync();
          fallbackSpeakTimer = setTimeout(() => {
            stopLipSync();
            resolve();
          }, Math.min(estDurationMs, 2600));
          return;
        }
        let finished = false;
        const done = () => {
          if (finished) return;
          finished = true;
          stopLipSync();
          resolve();
        };
        const fallback = () => {
          if (mySeq !== speakSeq) { done(); return; }
          if (!("speechSynthesis" in window)) {
            setAction(speakAction);
            startLipSync();
            fallbackSpeakTimer = setTimeout(done, Math.min(estDurationMs, 2400));
            return;
          }
          try {
            window.speechSynthesis.cancel();
            const utt = new SpeechSynthesisUtterance(clean);
            utt.lang = "zh-CN";
            utt.rate = 1.06;
            utt.onstart = () => { if (mySeq === speakSeq) { setAction(speakAction); startLipSync(); } };
            utt.onend = done;
            utt.onerror = done;
            window.speechSynthesis.speak(utt);
          } catch { done(); }
        };

        ttsAbort = new AbortController();
        fetch("/api/ai/tts", {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify({text: clean, gender: currentGender}),
          signal: ttsAbort.signal,
        })
          .then((res) => {
            if (mySeq !== speakSeq) throw Object.assign(new Error("stale"), {name: "AbortError"});
            if (!res.ok) throw new Error("TTS unavailable");
            return res.blob();
          })
          .then((blob) => {
            if (mySeq !== speakSeq) { done(); return; }
            if ("speechSynthesis" in window) { try { window.speechSynthesis.cancel(); } catch {} }
            activeAudioUrl = URL.createObjectURL(blob);
            const audio = new Audio(activeAudioUrl);
            activeAudio = audio;
            audio.onplay = () => { if (mySeq === speakSeq) { setAction(speakAction); startLipSync(); } };
            audio.onended = done;
            audio.onerror = fallback;
            audio.play().catch(fallback);
          })
          .catch((err) => {
            if (mySeq !== speakSeq || (err && err.name === "AbortError")) { done(); return; }
            fallback();
          });
      });
    }

    async function playComicBeats(beats, isWarning) {
      const list = Array.isArray(beats) ? beats.filter((b) => b && b.text) : [];
      if (!list.length) return false;
      stopSpeak();
      if (!muted) setSpeakingNow(true);
      const mySeq = speakSeq;
      const speakAction = isWarning ? "warning" : "speaking";

      let activeIdx = 0;
      const applyFrame = (url, idx) => {
        if (!url || mySeq !== speakSeq) return;
        setAvatarUrl(url, `漫畫分鏡 ${idx + 1} / ${list.length}`, "female");
        stages.forEach((s) => {
          if (!s || !s.idle) return;
          s.idle.classList.remove("comic-cutscene-pan");
          void s.idle.offsetWidth;
          s.idle.classList.add("comic-cutscene-pan");
        });
      };

      // Pipeline: kick off each beat's image independently as we go (never block Beat 1 speech!)
      const beatImgPromises = {};
      const startBeatImage = (idx) => {
        if (idx >= list.length || beatImgPromises[idx]) return;
        const b = list[idx];
        if (b.image_url) {
          beatImgPromises[idx] = Promise.resolve(b.image_url);
          return;
        }
        const sp = String(b.scene_prompt || "").trim();
        if (!sp) return;
        beatImgPromises[idx] = fetch("/api/ai/scene/generate", {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify({scene_prompt: sp, gender: currentGender, exclude_url: currentAvatarUrl, character: getCharacter(), art_style: getSavedArtStyle()}),
        })
          .then((r) => (r.ok ? r.json() : null))
          .then((d) => {
            const url = d && d.image_url ? d.image_url : null;
            if (url && mySeq === speakSeq && activeIdx === idx) {
              applyFrame(url, idx);
            }
            return url;
          })
          .catch(() => null);
      };

      for (let i = 0; i < list.length; i++) {
        if (mySeq !== speakSeq) return true;
        activeIdx = i;
        const b = list[i];

        // Start current beat's image immediately (if not already started) AND pipeline next beat in background
        startBeatImage(i);
        if (i + 1 < list.length) startBeatImage(i + 1);

        if (b.image_url) {
          applyFrame(b.image_url, i);
        } else if (beatImgPromises[i]) {
          beatImgPromises[i].then((url) => {
            if (url && mySeq === speakSeq && activeIdx === i) applyFrame(url, i);
          });
        }

        setComicBubble(b.text, isWarning);
        if (subtitleEl) {
          subtitleEl.textContent = b.text;
          subtitleEl.classList.toggle("warn", !!isWarning);
        }
        await speakSingleBeatPromise(b.text, speakAction, mySeq);
        if (mySeq !== speakSeq) return true;
        if (i < list.length - 1) {
          await new Promise((r) => setTimeout(r, 220));
        }
      }
      if (mySeq === speakSeq) {
        setSpeakingNow(false);
        if (!listening) setAction("idle");
      }
      return true;
    }

    function speak(text, actionOverride) {
      if (!text) return;
      stopSpeak();
      const clean = String(text).replace(/[*_`#⚠️❌✅]/g, " ").trim().slice(0, 260);
      if (!clean) return;

      const speakAction = actionOverride || "speaking";
      const estDurationMs = Math.max(1200, Math.min(7000, clean.length * 145));

      if (muted) {
        setAction(speakAction);
        startLipSync();
        fallbackSpeakTimer = setTimeout(() => {
          stopLipSync();
          if (!listening) setAction("idle");
        }, Math.min(estDurationMs, 2600));
        return;
      }

      setSpeakingNow(true);
      if (mossAvailable === false) {
        speakWebSpeechFallback(clean, speakAction, estDurationMs);
        return;
      }

      // Try Google Cloud TTS (WaveNet, gender-matched) via backend /api/ai/tts
      const mySeq = speakSeq;
      let fallbackUsed = false;
      const triggerFallback = () => {
        if (mySeq !== speakSeq || fallbackUsed) return;
        fallbackUsed = true;
        speakWebSpeechFallback(clean, speakAction, estDurationMs);
      };

      ttsAbort = new AbortController();
      fetch("/api/ai/tts", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({text: clean, gender: currentGender}),
        signal: ttsAbort.signal,
      })
        .then((res) => {
          if (mySeq !== speakSeq) throw Object.assign(new Error("stale"), {name: "AbortError"});
          if (!res.ok) {
            if (res.status === 503) mossAvailable = false;
            throw new Error("TTS unavailable");
          }
          mossAvailable = true;
          return res.blob();
        })
        .then((blob) => {
          if (mySeq !== speakSeq) return;
          if ("speechSynthesis" in window) {
            try { window.speechSynthesis.cancel(); } catch {}
          }
          activeAudioUrl = URL.createObjectURL(blob);
          const audio = new Audio(activeAudioUrl);
          activeAudio = audio;
          audio.onplay = () => {
            if (mySeq !== speakSeq) return;
            setAction(speakAction);
            startLipSync();
          };
          audio.onended = () => {
            if (mySeq !== speakSeq) return;
            stopLipSync();
            setSpeakingNow(false);
            if (!listening) setAction("idle");
          };
          audio.onerror = () => triggerFallback();
          audio.play().catch(() => triggerFallback());
        })
        .catch((err) => {
          if (mySeq !== speakSeq || (err && err.name === "AbortError")) return;
          triggerFallback();
        });
    }

    function updateMuteUi() {
      muteBtnEls.forEach((el) => {
        el.textContent = muted ? "🔇 靜音" : "🔊 語音開";
      });
    }

    muteBtnEls.forEach((btn) => {
      btn.addEventListener("click", () => {
        muted = !muted;
        if (muted) stopSpeak();
        updateMuteUi();
      });
    });
    updateMuteUi();

    function setMicUi(active) {
      micBtnEls.forEach((btn) => {
        btn.classList.toggle("listening", active);
        if (btn.dataset.fullLabel) {
          btn.textContent = active ? "⏹️ 停止錄音（錄完後待您確認）" : btn.dataset.fullLabel;
        }
      });
    }

    function startListening() {
      const Ctor = global.SpeechRecognition || global.webkitSpeechRecognition;
      if (!Ctor) {
        appendMessage("assistant", "當前瀏覽器不支援麥克風識別，請使用 Chrome / Edge，或點擊下方免鍵盤快捷指令。", true);
        return;
      }
      if (listening && recognition) {
        try { recognition.stop(); } catch {}
        return;
      }

      stopSpeak();
      recognition = new Ctor();
      recognition.lang = "zh-CN";
      recognition.continuous = false;
      recognition.interimResults = true;

      let captured = "";
      listening = true;
      setAction("listening");
      setMicUi(true);

      recognition.onresult = (ev) => {
        let interim = "";
        let finalTxt = "";
        for (let i = 0; i < ev.results.length; i++) {
          const r = ev.results[i];
          if (r.isFinal) finalTxt += r[0].transcript;
          else interim += r[0].transcript;
        }
        const combined = (finalTxt || interim).trim();
        if (combined) {
          captured = combined;
          // Show in confirmation bar WITHOUT auto-sending
          setPendingDraft(combined);
        }
      };

      recognition.onerror = (ev) => {
        const msg = ev.error === "not-allowed"
          ? "未獲得麥克風權限，請允許瀏覽器權限，或點擊下方免鍵盤快捷指令。"
          : "未識別到語音，請再按一次麥克風重試。";
        appendMessage("assistant", msg, true);
      };

      recognition.onend = () => {
        listening = false;
        setMicUi(false);
        setAction("idle");
        if (captured) {
          setPendingDraft(captured);
        }
      };

      try {
        recognition.start();
      } catch {
        listening = false;
        setMicUi(false);
        setAction("idle");
      }
    }

    micBtnEls.forEach((btn) => btn.addEventListener("click", startListening));

    // Editable voice confirmation text fields: keep all boxes in sync & Enter to send
    confirmTextEls.forEach((el) => {
      if (el.tagName === "INPUT" || el.tagName === "TEXTAREA") {
        el.addEventListener("input", () => {
          pendingVoiceDraft = el.value;
          confirmTextEls.forEach((other) => { if (other !== el) setFieldText(other, el.value); });
          inputEls.forEach((inp) => setFieldText(inp, el.value));
        });
        el.addEventListener("keydown", (e) => {
          if (e.key === "Enter") {
            e.preventDefault();
            const txt = getFieldText(el);
            if (!txt) return;
            clearPendingDraft();
            onSend && onSend(txt);
          }
        });
      }
    });

    inputEls.forEach((el) => {
      el.addEventListener("input", () => {
        if (pendingVoiceDraft) {
          pendingVoiceDraft = el.value;
          confirmTextEls.forEach((c) => setFieldText(c, el.value));
        }
        inputEls.forEach((other) => { if (other !== el) setFieldText(other, el.value); });
      });
    });

    // Confirmation bar handlers (Confirm Send / Re-record / Cancel)
    confirmSendEls.forEach((btn) => {
      btn.addEventListener("click", () => {
        const editedConfirm = confirmTextEls.map(getFieldText).find(Boolean);
        const editedInput = inputEls.map(getFieldText).find(Boolean);
        const txt = (editedConfirm || editedInput || pendingVoiceDraft || "").trim();
        if (!txt) return;
        clearPendingDraft();
        onSend && onSend(txt);
      });
    });

    confirmRetryEls.forEach((btn) => {
      btn.addEventListener("click", () => {
        clearPendingDraft();
        startListening();
      });
    });

    confirmCancelEls.forEach((btn) => {
      btn.addEventListener("click", () => {
        clearPendingDraft();
        setAction("idle");
      });
    });

    formEls.forEach((fEl, idx) => {
      fEl.addEventListener("submit", (e) => {
        e.preventDefault();
        const localInput = fEl.querySelector("input[type='text'], input:not([type])") || inputEls[idx] || inputEls[0];
        const txt = getFieldText(localInput);
        if (!txt) return;
        clearPendingDraft();
        onSend && onSend(txt);
      });
    });

    // Ensure initial static frame
    setAction("idle");
    showFrame("idle");

    return {
      setAction,
      appendMessage,
      speak,
      stopSpeak,
      setPendingDraft,
      clearPendingDraft,
      startListening,
      setAvatarUrl,
      getCharacter,
      setCharacter,
      getAvatarUrl: () => currentAvatarUrl,
      getGender: () => currentGender,
      setComicBubble,
      setTabletCard,
      applyDynamicScene,
      setThinkingCue,
      playComicBeats,
      clearMessages,
      isSpeaking: () => speakingNow,
      onSpeakingChange: (fn) => { if (typeof fn === "function") speakStateListeners.push(fn); },
    };
  }

  global.createAiAdvisorController = createAiAdvisorController;
})(window);
