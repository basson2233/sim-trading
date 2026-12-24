"""AI Advisor agent for sim-trading:
- Brain priority:
  1. Local Ollama (OLLAMA_URL + OLLAMA_MODEL, e.g. qwen3.8:27b) with native Function Calling
  2. Google Gemini 2.5 Flash (GEMINI_API_KEY) with native Function Calling
  3. Local natural Chinese/English rule fallback when no LLM is reachable
- Voice TTS:
  - OpenMOSS MOSS-TTS-Nano (local ONNX CPU server or MOSI cloud API) with browser WebSpeech fallback.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import secrets
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote_plus

import requests

log = logging.getLogger("sim-trading")

from .engine import Engine, TradingError
from .symbols import SymbolError, normalize
from .universe import UNIVERSE

GEMINI_MODEL = "gemini-2.5-flash"

INDEX_SYMBOLS = [
    ("^GSPC", "標普 500", "S&P 500", 5950.0),
    ("^IXIC", "納斯達克", "NASDAQ", 19400.0),
]

HIGH_VOL_SYMBOLS = {"NVDA", "TSLA", "AMD", "META", "PLTR", "COIN", "BABA", "PDD", "NFLX", "NIO", "LI", "XPEV"}
KNOWN_TICKERS = {row["symbol"] for row in UNIVERSE}

_NAME_ALIASES: list[tuple[str, str]] = [
    ("蘋果", "AAPL"), ("苹果", "AAPL"), ("apple", "AAPL"),
    ("英偉達", "NVDA"), ("英伟达", "NVDA"), ("輝達", "NVDA"), ("辉达", "NVDA"), ("nvidia", "NVDA"),
    ("微軟", "MSFT"), ("微软", "MSFT"), ("microsoft", "MSFT"),
    ("谷歌", "GOOGL"), ("google", "GOOGL"), ("alphabet", "GOOGL"),
    ("亞馬遜", "AMZN"), ("亚马逊", "AMZN"), ("amazon", "AMZN"),
    ("特斯拉", "TSLA"), ("tesla", "TSLA"),
    ("meta", "META"), ("臉書", "META"), ("脸书", "META"),
    ("摩根大通", "JPM"), ("jpmorgan", "JPM"),
    ("強生", "JNJ"), ("强生", "JNJ"),
    ("可口可樂", "KO"), ("可口可乐", "KO"),
    ("標普", "SPY"), ("标普", "SPY"),
    ("納指", "QQQ"), ("纳指", "QQQ"), ("納斯達克", "QQQ"), ("纳斯达克", "QQQ"),
    ("道瓊斯", "DIA"), ("道琼斯", "DIA"),
    ("阿里巴巴", "BABA"), ("阿里", "BABA"),
    ("拼多多", "PDD"),
    ("博通", "AVGO"),
    ("超微", "AMD"),
    ("奈飛", "NFLX"), ("奈飞", "NFLX"), ("netflix", "NFLX"),
    ("伯克希爾", "BRK-B"), ("伯克希尔", "BRK-B"),
    ("沃爾瑪", "WMT"), ("沃尔玛", "WMT"),
    ("好市多", "COST"),
    ("寶潔", "PG"), ("宝洁", "PG"),
]
for _row in UNIVERSE:
    if _row.get("name_zh"):
        _NAME_ALIASES.append((_row["name_zh"], _row["symbol"]))
_NAME_ALIASES.sort(key=lambda pair: len(pair[0]), reverse=True)


_VERTEX_TOKEN_CACHE: dict[str, Any] = {"token": "", "expires_at": 0.0}


def get_vertex_config() -> dict:
    project = (os.environ.get("VERTEX_PROJECT") or "").strip()
    location = (os.environ.get("VERTEX_LOCATION") or "us-central1").strip()
    model = (os.environ.get("VERTEX_MODEL") or GEMINI_MODEL).strip()
    return {"enabled": bool(project), "project": project, "location": location, "model": model}


def _get_gcp_access_token() -> str:
    env_tok = (os.environ.get("VERTEX_ACCESS_TOKEN") or "").strip()
    if env_tok:
        return env_tok
    now = time.time()
    if _VERTEX_TOKEN_CACHE["token"] and now < _VERTEX_TOKEN_CACHE["expires_at"] - 60:
        return _VERTEX_TOKEN_CACHE["token"]
    try:
        r = requests.get(
            "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
            headers={"Metadata-Flavor": "Google"},
            timeout=3,
        )
        if r.status_code == 200:
            data = r.json()
            tok = data.get("access_token") or ""
            exp = float(data.get("expires_in") or 3000)
            if tok:
                _VERTEX_TOKEN_CACHE["token"] = tok
                _VERTEX_TOKEN_CACHE["expires_at"] = now + exp
                return tok
    except Exception:
        pass
    return ""


def get_deepseek_config() -> dict:
    api_key = (os.environ.get("DEEPSEEK_API_KEY") or os.environ.get("OPENAI_API_KEY") or "").strip()
    base_url = (os.environ.get("DEEPSEEK_BASE_URL") or "https://api.deepseek.com").strip().rstrip("/")
    model = (os.environ.get("DEEPSEEK_MODEL") or "deepseek-chat").strip()
    return {"enabled": bool(api_key), "api_key": api_key, "base_url": base_url, "model": model}


def get_gemini_api_key() -> str:
    return (os.environ.get("GEMINI_API_KEY") or os.environ.get("VITE_GEMINI_API_KEY") or "").strip()


def get_ollama_config() -> dict:
    url = (os.environ.get("OLLAMA_URL") or "").strip().rstrip("/")
    model = (os.environ.get("OLLAMA_MODEL") or "").strip()
    enabled = bool(url and model)
    return {"enabled": enabled, "url": url, "model": model}


def get_moss_config() -> dict:
    api_key = (os.environ.get("MOSS_API_KEY") or os.environ.get("VITE_MOSS_API_KEY") or "").strip()
    api_url = (
        os.environ.get("MOSS_API_URL")
        or os.environ.get("VITE_MOSS_API_ENDPOINT")
        or "https://studio.mosi.cn/api/v1/audio/speech"
    ).strip()
    model = (os.environ.get("MOSS_MODEL") or os.environ.get("VITE_MOSS_MODEL") or "moss-tts-nano").strip()
    voice = (os.environ.get("MOSS_VOICE") or "zh_1").strip()
    is_self_hosted = bool(api_url) and ("studio.mosi.cn" not in api_url)
    enabled = bool(api_key) or is_self_hosted
    return {
        "enabled": enabled,
        "api_key": api_key,
        "api_url": api_url,
        "model": model,
        "voice": voice,
    }


GOOGLE_TTS_VOICE = ("yue-HK", "yue-HK-Standard-A")


def is_google_tts_enabled() -> bool:
    return (os.environ.get("GOOGLE_TTS_ENABLED") or "").strip() == "1"


def synthesize_google_tts(text: str, gender: str = "female") -> tuple[bytes, str] | None:
    """Synthesize authentic Hong Kong Cantonese young female speech via Google Cloud TTS (yue-HK-Standard-A)."""
    if not is_google_tts_enabled():
        return None
    clean = (text or "").strip()[:300]
    if not clean:
        return None
    token = _get_gcp_access_token()
    if not token:
        return None
    lang_code, voice_name = GOOGLE_TTS_VOICE
    payload = {
        "input": {"text": clean},
        "voice": {"languageCode": lang_code, "name": voice_name},
        "audioConfig": {"audioEncoding": "MP3", "speakingRate": 1.04, "pitch": 1.0},
    }
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    quota_proj = (os.environ.get("FIRESTORE_PROJECT") or os.environ.get("GOOGLE_CLOUD_PROJECT") or "").strip()
    if quota_proj:
        headers["X-Goog-User-Project"] = quota_proj
    try:
        resp = requests.post(
            "https://texttospeech.googleapis.com/v1/text:synthesize",
            headers=headers,
            json=payload,
            timeout=12,
        )
        if resp.status_code == 200:
            b64 = resp.json().get("audioContent") or ""
            if b64:
                return base64.b64decode(b64), "audio/mpeg"
        else:
            log.warning("Google TTS HTTP %s: %s", resp.status_code, (resp.text or "")[:200])
    except Exception as exc:
        log.warning("Google TTS error: %s", exc)
    return None


def synthesize_siliconflow_moss_tts(text: str) -> tuple[bytes, str] | None:
    """Synthesize natural young female Cantonese speech via SiliconFlow (CosyVoice2 Cantonese or MOSS-TTSD)."""
    sf_key = (os.environ.get("SILICONFLOW_API_KEY") or "").strip()
    if not sf_key or (os.environ.get("SILICONFLOW_TTS_ENABLED", "1").strip() == "0"):
        return None
    clean = (text or "").strip()[:300]
    if not clean:
        return None
    model = (os.environ.get("SILICONFLOW_TTS_MODEL") or "FunAudioLLM/CosyVoice2-0.5B").strip()
    default_voice = f"{model}:diana"
    voice = (os.environ.get("SILICONFLOW_TTS_VOICE") or default_voice).strip()
    if ":" in voice and not voice.startswith(f"{model}:"):
        voice = f"{model}:{voice.split(':')[-1]}"
    base_url = (os.environ.get("SILICONFLOW_BASE_URL") or "https://api.siliconflow.cn").strip().rstrip("/")
    if "cosyvoice" in model.lower():
        style_prompt = (os.environ.get("SILICONFLOW_TTS_PROMPT") or "").strip()
        spoken_input = f"{style_prompt}<|endofprompt|>{clean}" if style_prompt else clean
    else:
        spoken_input = clean if clean.startswith("[S1]") else f"[S1]{clean}"
    payload = {
        "model": model,
        "input": spoken_input,
        "voice": voice,
        "response_format": "mp3",
    }
    try:
        resp = requests.post(
            f"{base_url}/v1/audio/speech",
            headers={"Authorization": f"Bearer {sf_key}", "Content-Type": "application/json"},
            json=payload,
            timeout=20,
        )
        if resp.status_code == 200 and resp.content and len(resp.content) > 500:
            ctype = resp.headers.get("content-type", "audio/mpeg").split(";")[0].strip()
            if not ctype.startswith("audio/"):
                ctype = "audio/mpeg"
            return resp.content, ctype
        log.warning("SiliconFlow TTS HTTP %s: %s", resp.status_code, (resp.text or "")[:200])
    except Exception as exc:
        log.warning("SiliconFlow TTS error: %s", exc)
    return None


def synthesize_moss_tts(text: str, gender: str = "female") -> tuple[bytes, str] | None:
    """Synthesize speech: SiliconFlow (CosyVoice2 Cantonese / MOSS-TTSD) -> Google Cloud TTS -> legacy MOSS."""
    sf_res = synthesize_siliconflow_moss_tts(text)
    if sf_res is not None:
        return sf_res
    g_res = synthesize_google_tts(text, gender="female")
    if g_res is not None:
        return g_res
    cfg = get_moss_config()
    if not cfg["enabled"]:
        return None
    clean = (text or "").strip()[:300]
    if not clean:
        return None
    headers = {"Content-Type": "application/json"}
    if cfg["api_key"]:
        headers["Authorization"] = f"Bearer {cfg['api_key']}"
    payload = {
        "model": cfg["model"],
        "input": clean,
        "voice": cfg["voice"],
    }
    try:
        resp = requests.post(cfg["api_url"], headers=headers, json=payload, timeout=30)
        if resp.status_code != 200 or not resp.content:
            return None
        ctype = resp.headers.get("content-type", "audio/wav").split(";")[0].strip()
        if not ctype.startswith("audio/"):
            ctype = "audio/wav"
        return resp.content, ctype
    except Exception:
        return None


def get_ai_status() -> dict:
    deepseek = get_deepseek_config()
    vertex = get_vertex_config()
    ollama = get_ollama_config()
    gemini_key = get_gemini_api_key()
    moss = get_moss_config()

    if deepseek["enabled"]:
        connected = True
        model = deepseek["model"]
        llm_label = f"DeepSeek ({deepseek['model']})"
    elif vertex["enabled"]:
        connected = True
        model = vertex["model"]
        llm_label = f"Vertex AI ({vertex['model']})"
    elif ollama["enabled"]:
        connected = True
        model = ollama["model"]
        llm_label = f"Ollama ({ollama['model']})"
    elif gemini_key:
        connected = True
        model = GEMINI_MODEL
        llm_label = f"Gemini {GEMINI_MODEL}"
    else:
        connected = False
        model = "local-fallback"
        llm_label = "本地指令引擎"

    sf_tts = bool((os.environ.get("SILICONFLOW_API_KEY") or "").strip()) and (os.environ.get("SILICONFLOW_TTS_ENABLED", "1").strip() != "0")
    g_tts = is_google_tts_enabled()
    if sf_tts:
        tts_connected = True
        tts_model = os.environ.get("SILICONFLOW_TTS_MODEL") or "FunAudioLLM/CosyVoice2-0.5B"
        tts_label = "SiliconFlow 標準普通話女聲 (CosyVoice2)" if "cosyvoice" in tts_model.lower() else f"SiliconFlow ({tts_model})"
    elif g_tts:
        tts_connected = True
        tts_model = "yue-HK-Standard-A"
        tts_label = "Google 粵語女聲 (yue-HK)"
    elif moss["enabled"]:
        tts_connected = True
        tts_model = moss["model"]
        tts_label = f"MOSS ({moss['model']})"
    else:
        tts_connected = False
        tts_model = "webspeech"
        tts_label = "瀏覽器語音"
    return {
        "connected": connected,
        "model": model,
        "tts_connected": tts_connected,
        "tts_model": tts_model,
        "label": f"{llm_label} · {tts_label}",
    }


def _strip_think(text: str) -> str:
    return re.sub(r"<think>[\s\S]*?</think>", "", text or "").strip()


def _extract_beats(raw_text: str) -> tuple[str, list[dict[str, str]], list[str]]:
    """Parse multi-beat comic cutscene format:
    [BEAT: spoken line | SCENE: short English visual description]
    plus [SUGGESTIONS: a | b | c].
    Returns (full_reply, beats, suggestions).
    """
    text_no_sug, suggestions = _extract_suggestions(raw_text)
    beat_matches = list(re.finditer(
        r"[\[\【]\s*BEAT\s*[:：]\s*(.+?)\s*(?:[|｜]\s*SCENE\s*[:：]\s*(.+?))?\s*[\]\】]",
        text_no_sug,
        re.IGNORECASE | re.DOTALL,
    ))
    if beat_matches:
        beats: list[dict[str, str]] = []
        for m in beat_matches[:3]:
            line = re.sub(r"\s+", " ", (m.group(1) or "").strip())
            scene = re.sub(r"\s+", " ", (m.group(2) or "").strip())[:240]
            if line:
                beats.append({"text": line, "scene_prompt": scene})
        if beats:
            full_reply = " ".join(b["text"] for b in beats).strip()
            return full_reply, beats, suggestions

    # Fallback: strip single [SCENE: ...] if present and split into 2 natural sentences
    clean_text, single_scene = _extract_scene(text_no_sug)
    parts = [p.strip() for p in re.split(r"(?<=[。！？!?])\s*", clean_text) if p.strip()]
    if len(parts) >= 2:
        beats = [
            {"text": parts[0], "scene_prompt": single_scene or "thinking warmly while checking a glowing tablet by a sunlit Hong Kong window"},
            {"text": "".join(parts[1:]), "scene_prompt": "smiling warmly toward viewer in a sunlit Hong Kong financial lounge overlooking Victoria Harbour"},
        ]
    elif clean_text:
        beats = [{"text": clean_text, "scene_prompt": single_scene}]
    else:
        beats = []
    return clean_text, beats, suggestions


def _extract_scene(raw_text: str) -> tuple[str, str]:
    """Extract [SCENE: <english visual scene description>] from LLM reply and strip it."""
    text = (raw_text or "").strip()
    m = re.search(r"[\[\【]\s*SCENE\s*[:：]\s*(.+?)\s*[\]\】]", text, re.IGNORECASE | re.DOTALL)
    if not m:
        return text, ""
    clean = (text[:m.start()] + " " + text[m.end():]).strip()
    clean = re.sub(r"\s{2,}", " ", clean)
    return clean, m.group(1).strip()[:260]


def _extract_suggestions(raw_text: str) -> tuple[str, list[str]]:
    """Extract [SUGGESTIONS: a | b | c] anywhere in LLM reply (or trailing [a | b | c]) and strip it."""
    text = (raw_text or "").strip()
    m = re.search(r"[\[\【]\s*SUGGESTIONS\s*[:：]\s*(.+?)\s*[\]\】]", text, re.IGNORECASE | re.DOTALL)
    if not m:
        m = re.search(r"[\[\【]\s*([^\[\]\【\】]{2,40}[|｜][^\[\]\【\】]{2,80})\s*[\]\】]\s*$", text, re.DOTALL)
    if not m:
        return text, []
    clean_reply = (text[:m.start()] + " " + text[m.end():]).strip()
    clean_reply = re.sub(r"\s{2,}", " ", clean_reply)
    raw_items = re.split(r"\s*[|｜/]\s*", m.group(1).strip())
    suggestions: list[str] = []
    for item in raw_items:
        s = item.strip().strip("\"'「」『』").strip()
        if s and len(s) <= 24 and s not in suggestions:
            suggestions.append(s)
        if len(suggestions) >= 3:
            break
    return clean_reply, suggestions


def _format_history(history: list[dict] | None) -> str:
    if not history:
        return ""
    lines: list[str] = []
    for item in history[-6:]:
        if not isinstance(item, dict):
            continue
        role = "用戶" if item.get("role") == "user" else "Evelyn"
        txt = str(item.get("text") or "").strip()[:160]
        if txt:
            lines.append(f"{role}：{txt}")
    return "\n".join(lines)


def _parse_cn_number(token: str) -> int | None:
    token = (token or "").strip()
    if not token:
        return None
    if token.isdigit():
        return int(token)
    digit_map = {"零": 0, "一": 1, "二": 2, "兩": 2, "两": 2, "三": 3, "四": 4,
                 "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    unit_map = {"十": 10, "百": 100, "千": 1000}
    total = 0
    current = 0
    matched_any = False
    for ch in token:
        if ch in digit_map:
            current = digit_map[ch]
            matched_any = True
        elif ch in unit_map:
            unit = unit_map[ch]
            if current == 0:
                current = 1
            total += current * unit
            current = 0
            matched_any = True
        else:
            return None
    total += current
    return total if matched_any and total > 0 else None


_NON_TICKER_WORDS = frozenset({
    "AI", "US", "UK", "HK", "ET", "OK", "TV", "ID", "IP", "UI", "UX",
    "PPT", "ETF", "USD", "HKD", "RTH", "PRE", "BUY", "SELL", "ALL", "MAX",
    "MIN", "API", "MCP", "LLM", "PDF", "URL", "APP", "NEW", "TOP", "HOT",
    "FOR", "THE", "AND", "NOT", "YES", "WHO", "HOW", "WHY", "CAN", "YOU",
})


def _find_mentioned_symbols(text: str) -> list[str]:
    found: list[str] = []
    upper = text.upper()
    # Use ASCII-only boundaries because Chinese characters are \w in Python regex
    # (so "买入asts这个" or "10%asts" would not match \b...\b).
    for m in re.finditer(r"(?<![A-Za-z])([A-Z]{1,5}(?:-[A-Z])?)(?![A-Za-z])", upper):
        sym = m.group(1)
        if sym in KNOWN_TICKERS and sym not in found:
            found.append(sym)
    lower = text.lower()
    for alias, sym in _NAME_ALIASES:
        if alias.lower() in lower and sym not in found:
            found.append(sym)
    # Fallback: if no known ticker matched, capture explicit ASCII tickers (e.g. ASTS, PLTR, ANT)
    # next to trading/quote/allocation words so newly-listed or non-curated US stocks still work.
    if not found and any(k in lower for k in ("买", "買", "卖", "賣", "股", "配置", "仓", "倉", "查", "看", "quote", "buy", "sell")):
        for m in re.finditer(r"(?<![A-Za-z])([A-Z]{2,5}(?:-[A-Z])?)(?![A-Za-z])", upper):
            sym = m.group(1)
            if sym not in _NON_TICKER_WORDS and sym not in found:
                found.append(sym)
    return found


def fetch_us_indices(feed: Any) -> list[dict]:
    results = []
    for sym, name_zh, name_en, anchor in INDEX_SYMBOLS:
        try:
            q = feed.quote(sym)
            results.append({
                "symbol": sym,
                "name_zh": name_zh,
                "name_en": name_en,
                "price": round(float(q.price), 2),
                "prev_close": round(float(q.prev_close), 2),
                "change": round(float(q.change), 2),
                "change_pct": round(float(q.change_pct), 2),
                "source": q.source,
                "session": q.session,
            })
        except Exception:
            results.append({
                "symbol": sym,
                "name_zh": name_zh,
                "name_en": name_en,
                "price": anchor,
                "prev_close": anchor,
                "change": 0.0,
                "change_pct": 0.0,
                "source": "simulated",
                "session": "RTH",
            })
    return results


def fetch_stock_news(symbol: str = "", query: str = "", limit: int = 5) -> dict:
    """Fetch real-time US stock headlines via Google News RSS & Yahoo Finance RSS (no API key required)."""
    sym = (symbol or "").strip().upper()
    q = (query or "").strip()
    search_q = f"{sym} stock" if sym else (f"{q} stock" if q else "US stock market")
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    headers = {"User-Agent": "Mozilla/5.0 (compatible; SimTradingBot/1.0)"}

    rss_urls = [
        f"https://news.google.com/rss/search?q={quote_plus(search_q + ' when:3d')}&hl=en-US&gl=US&ceid=US:en",
    ]
    if sym:
        rss_urls.append(f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={quote_plus(sym)}&region=US&lang=en-US")

    headlines: list[dict[str, str]] = []
    for url in rss_urls:
        try:
            resp = requests.get(url, headers=headers, timeout=6)
            if resp.status_code != 200 or not resp.content:
                continue
            root = ET.fromstring(resp.content)
            for item in root.findall(".//item"):
                title = (item.findtext("title") or "").strip()
                pub = (item.findtext("pubDate") or "").strip()
                src_el = item.find("source")
                src = (src_el.text or "").strip() if src_el is not None else ""
                if title:
                    headlines.append({"title": title, "published": pub, "source": src})
                if len(headlines) >= limit:
                    break
            if headlines:
                break
        except Exception:
            continue

    return {
        "ok": len(headlines) > 0,
        "today_utc": today_str,
        "query": search_q,
        "headlines": headlines,
        "note": "如無新聞請如實告知用戶暫時查不到最新新聞，切勿編造！" if not headlines else "請僅根據以上真實新聞標題與發布時間總結回覆用戶，切勿編造未出現的財報或消息。",
    }


_FUNDAMENTALS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_BOND_ETFS = frozenset({"BND", "AGG", "TLT", "IEF", "SHY", "SGOV", "BIL", "LQD", "VCIT", "VCSH", "HYG"})
_BROAD_ETFS = frozenset({"SPY", "VOO", "IVV", "VTI", "QQQ", "QQQM", "DIA", "IWM", "VT"})
_DEFENSIVE_STOCKS = frozenset({"JNJ", "PG", "KO", "PEP", "WMT", "COST", "UNH", "XOM", "CVX", "MCD", "VZ", "T"})


def fetch_holding_fundamentals(symbols: list[str], ttl: int = 180) -> dict[str, dict[str, Any]]:
    """Batch-fetch key US stock/ETF fundamentals via Yahoo Finance v7 quote (crumb session)."""
    clean_syms: list[str] = []
    for raw in symbols or []:
        s = str(raw or "").strip().upper()
        if s and s not in clean_syms:
            clean_syms.append(s)
    if not clean_syms:
        return {}

    now = time.time()
    out: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for s in clean_syms:
        hit = _FUNDAMENTALS_CACHE.get(s)
        if hit and now - hit[0] < ttl:
            out[s] = hit[1]
        else:
            missing.append(s)
    if not missing:
        return out

    try:
        sess = requests.Session()
        sess.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})
        sess.get("https://fc.yahoo.com", timeout=3)
        crumb = (sess.get("https://query2.finance.yahoo.com/v1/test/getcrumb", timeout=3).text or "").strip()
        if not crumb:
            return out
        r = sess.get(
            "https://query2.finance.yahoo.com/v7/finance/quote",
            params={"symbols": ",".join(missing), "crumb": crumb},
            timeout=4,
        )
        if r.status_code != 200:
            return out
        rows = ((r.json().get("quoteResponse") or {}).get("result")) or []
        for item in rows:
            sym = str(item.get("symbol") or "").upper()
            if not sym:
                continue
            mc = item.get("marketCap")
            div = item.get("dividendYield")
            if div is not None and float(div) > 0 and float(div) < 0.2:
                div_pct = round(float(div) * 100.0, 2)
            elif div is not None:
                div_pct = round(float(div), 2)
            else:
                div_pct = None
            data = {
                "symbol": sym,
                "name": item.get("longName") or item.get("shortName") or sym,
                "quote_type": item.get("quoteType") or "",
                "price": round(float(item["regularMarketPrice"]), 2) if item.get("regularMarketPrice") is not None else None,
                "change_pct": round(float(item["regularMarketChangePercent"]), 2) if item.get("regularMarketChangePercent") is not None else None,
                "trailing_pe": round(float(item["trailingPE"]), 2) if item.get("trailingPE") is not None else None,
                "forward_pe": round(float(item["forwardPE"]), 2) if item.get("forwardPE") is not None else None,
                "price_to_book": round(float(item["priceToBook"]), 2) if item.get("priceToBook") is not None else None,
                "eps_ttm": round(float(item["epsTrailingTwelveMonths"]), 2) if item.get("epsTrailingTwelveMonths") is not None else None,
                "market_cap_b": round(float(mc) / 1e9, 1) if mc else None,
                "dividend_yield_pct": div_pct,
                "fifty_two_week_high": round(float(item["fiftyTwoWeekHigh"]), 2) if item.get("fiftyTwoWeekHigh") is not None else None,
                "fifty_two_week_low": round(float(item["fiftyTwoWeekLow"]), 2) if item.get("fiftyTwoWeekLow") is not None else None,
            }
            _FUNDAMENTALS_CACHE[sym] = (now, data)
            out[sym] = data
    except Exception as exc:
        log.warning("Holding fundamentals batch fetch skipped: %s", exc)
    return out


def build_holding_analysis_digest(
    positions: list[dict[str, Any]] | None,
    total: dict[str, Any] | None = None,
    max_holdings: int = 5,
    fetch_external: bool = True,
) -> dict[str, Any]:
    """Assemble recent news + fundamentals + portfolio style + 1 pro + 1 con for the user's holdings."""
    pos_list = [p for p in (positions or []) if float(p.get("qty") or 0) > 0]
    pos_list.sort(key=lambda p: float(p.get("market_value") or 0), reverse=True)
    top_pos = pos_list[:max_holdings]

    equity = float((total or {}).get("equity") or 0)
    if equity <= 0:
        equity = sum(float(p.get("market_value") or 0) for p in pos_list) or 1.0

    syms = [str(p.get("symbol") or "").upper() for p in top_pos if p.get("symbol")]
    funds_map = fetch_holding_fundamentals(syms) if (fetch_external and syms) else {}

    holdings: list[dict[str, Any]] = []
    tech_wt = 0.0
    broad_wt = 0.0
    bond_wt = 0.0
    def_wt = 0.0
    max_single_sym = ""
    max_single_wt = 0.0

    for p in pos_list:
        sym = str(p.get("symbol") or "").upper()
        mv = float(p.get("market_value") or 0)
        wt = round((mv / equity) * 100.0, 1)
        if wt > max_single_wt:
            max_single_wt = wt
            max_single_sym = sym
        if sym in HIGH_VOL_SYMBOLS:
            tech_wt += wt
        if sym in _BROAD_ETFS:
            broad_wt += wt
        if sym in _BOND_ETFS:
            bond_wt += wt
        if sym in _DEFENSIVE_STOCKS:
            def_wt += wt

    for p in top_pos:
        sym = str(p.get("symbol") or "").upper()
        mv = float(p.get("market_value") or 0)
        wt = round((mv / equity) * 100.0, 1)
        news_items: list[dict[str, str]] = []
        if fetch_external and sym:
            try:
                news_res = fetch_stock_news(symbol=sym, limit=2)
                news_items = news_res.get("headlines") or []
            except Exception:
                news_items = []
        holdings.append({
            "symbol": sym,
            "name": p.get("name") or (funds_map.get(sym) or {}).get("name") or sym,
            "weight_pct": wt,
            "market_value": round(mv, 2),
            "unrealized_pnl_pct": round(float(p.get("unrealized_pnl_pct") or 0), 2),
            "fundamentals": funds_map.get(sym) or {},
            "recent_news": news_items,
        })

    if not pos_list:
        style = "空仓观望型"
        pro = "现金充裕、回撤风险极低，进退非常灵活。"
        con = "长期空仓容易错过市场复利与优质资产的长期盈利增长。"
    elif bond_wt >= 10.0 and broad_wt >= 25.0:
        style = "股债核心均衡型"
        pro = "已用宽基 ETF 与债券打底，整体抗回撤与长期复利基础扎实。"
        con = (
            f"进攻端科技成长权重偏高（约 {tech_wt:.0f}%），科技回调时净值仍会有明显波动。"
            if tech_wt >= 30.0
            else f"单只持仓 {max_single_sym} 占比较高（{max_single_wt:.1f}%），行业轮动时弹性可能受限。"
        )
    elif tech_wt >= 45.0:
        style = "高弹性科技成长集中型"
        pro = "紧扣 AI 与科技高景气赛道，牛市进攻弹性与长期盈利空间突出。"
        con = f"科技成长集中度高达 {tech_wt:.0f}%，一旦板块估值杀跌或利空冲击，组合回撤会同步放大。"
    elif broad_wt >= 45.0:
        style = "宽基底仓稳健型"
        pro = "以宽基指数 ETF 为核心底仓，有效分散了个别公司的经营黑天鹅风险。"
        con = "缺乏医疗/能源/必需消费等低相关卫星或现金对冲，市场普跌时防御偏弱。"
    elif def_wt >= 45.0:
        style = "防御价值型"
        pro = "现金流稳健且行业抗跌性强，在震荡市中能较好守住本金与心态。"
        con = "高成长进攻资产偏少，牛市行情中整体收益可能明显跑输宽基指数。"
    else:
        style = "多元混合型"
        pro = "持仓标的分布较分散，单一公司突发利空对总资产的冲击相对可控。"
        con = f"最大单票 {max_single_sym} 占比 {max_single_wt:.1f}%，缺乏清晰的核心-卫星配比与股债缓冲。"

    return {
        "holdings": holdings,
        "portfolio_style": style,
        "pro": pro,
        "con": con,
        "stats": {
            "count": len(pos_list),
            "tech_growth_pct": round(tech_wt, 1),
            "broad_etf_pct": round(broad_wt, 1),
            "bond_pct": round(bond_wt, 1),
            "defensive_pct": round(def_wt, 1),
            "top_symbol": max_single_sym,
            "top_weight_pct": max_single_wt,
        },
    }


def _assess_concentration(portfolio: dict) -> tuple[bool, str | None, float]:
    total = portfolio.get("total") or {}
    equity = max(float(total.get("equity") or 1), 1.0)
    for pos in portfolio.get("positions") or []:
        sym = pos.get("symbol") or ""
        mv = float(pos.get("market_value") or 0)
        weight_pct = (mv / equity) * 100.0
        if sym in HIGH_VOL_SYMBOLS and weight_pct > 50.0:
            return True, sym, round(weight_pct, 1)
    return False, None, 0.0


# ---------------------------------------------------------------------------
# Shared Tool Schemas (OpenAI / Ollama format + Gemini format)
# ---------------------------------------------------------------------------
OPENAI_TRADING_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "place_us_order",
            "description": "買入或賣出指定美股/ETF（市價單或限價單）。若用戶說金額，先用 get_stock_quote 查現價再換算股數下單。",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "美股代號，例如 AAPL, NVDA, TSLA, SPY, QQQ"},
                    "side": {"type": "string", "enum": ["BUY", "SELL"], "description": "BUY 買入或 SELL 賣出"},
                    "qty": {"type": "integer", "description": "股數（正整數）"},
                    "order_type": {"type": "string", "enum": ["MARKET", "LIMIT"], "description": "訂單類型，預設 MARKET"},
                    "limit_price": {"type": "number", "description": "僅限價單必填"},
                    "reason": {"type": "string", "description": "簡短中文交易理由"},
                },
                "required": ["symbol", "side", "qty"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sell_all_positions",
            "description": "賣出用戶當前帳戶內的全部可賣美股持倉（一鍵清倉）。",
            "parameters": {
                "type": "object",
                "properties": {"reason": {"type": "string", "description": "清倉理由"}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_portfolio_summary",
            "description": "查詢用戶最新的總資產、現金、全部持倉明細、未成交掛單、未實現盈虧、總回報率及集中度風險。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_pending_orders",
            "description": "查詢用戶當前所有未成交（排隊中 / PENDING）的限價掛單明細（單號、標的、買賣方向、股數、限價、時段）。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_pending_orders",
            "description": "取消用戶的未成交（PENDING）掛單。可按 order_id 取消單筆、按 symbol 取消指定標的的掛單，或設 cancel_all=true（或留空全部參數）一次取消所有未成交訂單。",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "integer", "description": "指定訂單單號（可選，例如 32）"},
                    "symbol": {"type": "string", "description": "只取消指定美股代號的未成交掛單（可選，如 MSFT）"},
                    "cancel_all": {"type": "boolean", "description": "是否取消全部未成交掛單（預設 false；未填 order_id 與 symbol 時亦會取消全部未成交訂單）"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_market_indices",
            "description": "查詢最新標普 500 (^GSPC) 與納斯達克 (^IXIC) 指數點位與漲跌幅。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_stock_quote",
            "description": "查詢單隻美股最新實時/模擬報價與漲跌幅。",
            "parameters": {
                "type": "object",
                "properties": {"symbol": {"type": "string", "description": "美股代號，如 AAPL, NVDA"}},
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_stock_news",
            "description": "聯網查詢指定美股或美股大盤最近 1~3 天的真實最新新聞標題與發布日期。只要用戶問新聞、消息、昨晚動態，必須先調用此工具，嚴禁憑記憶編造！",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "美股代號（可選），例如 NVDA, AAPL, TSLA"},
                    "query": {"type": "string", "description": "新聞關鍵字（可選），例如 Nvidia, Apple, US stock market"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "change_advisor_avatar",
            "description": "即時生成或更換客戶經理的漫畫風格形象圖片。當用戶說「換一張圖」「換個風格」「換個男顧問」「換成賽博朋克/港漫/日系漫畫」時務必調用此工具！",
            "parameters": {
                "type": "object",
                "properties": {
                    "style_prompt": {"type": "string", "description": "用戶想要的漫畫風格或角色描述，例如：賽博朋克夜維港女顧問、陽光男顧問、熱血港漫馬尾導師"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_user_textbook",
            "description": "讀取用戶當前最新的 AI 專屬漫畫教材（等級、標題、各頁劇情與 PPT 內容、小測成績與錯題）、最新投資漫畫以及目前寫給生成 AI 的提示詞。當用戶讓你看教材、點評教材、給生成建議或寫提示詞給生成 AI 時務必先調用！",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "submit_generator_prompt",
            "description": "為負責生成「投資漫畫」或「AI 專屬漫畫教材」的生成 AI 撰寫並保存專屬提示詞指令（prompt_text）與改進建議（suggestions），畫風固定預設新海誠風。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "enum": ["lesson", "comic", "both"],
                        "description": "提示詞適用對象：lesson（AI 漫畫教材）、comic（投資漫畫）或 both（兩者皆用，預設 both）",
                    },
                    "prompt_text": {
                        "type": "string",
                        "description": "寫給生成 AI 的明確創作指令（例如：重点剖析我高仓位科技股回调风险，改用侦探破案剧情与地铁/天台取景，PPT 对比跨行业与标普500波动）",
                    },
                    "suggestions": {
                        "type": "string",
                        "description": "對目前教材或漫畫的簡短診斷與改進建議（1~2 句，給用戶看的點評）",
                    },
                    "art_style": {
                        "type": "string",
                        "description": "可選保留相容欄位，一般留空維持預設新海誠畫風即可",
                    },
                    "trigger_now": {
                        "type": "boolean",
                        "description": "若用戶明確要求「現在立刻照這個重新生成教材」，設為 true，否則預設 false",
                    },
                },
                "required": ["prompt_text"],
            },
        },
    },
]

OPENAI_REGISTER_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "prefill_registration",
            "description": "當用戶要求幫忙填寫開戶表單或說出想要的用戶名/電郵時調用，自動把用戶名與電郵填入註冊表單。",
            "parameters": {
                "type": "object",
                "properties": {
                    "username": {"type": "string", "description": "用戶名，例如 Alex_HKU"},
                    "email": {"type": "string", "description": "電郵地址"},
                },
                "required": ["username", "email"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_stock_quote",
            "description": "查詢任意美股最新實時/模擬股價與漲跌幅（如蘋果 AAPL、英偉達 NVDA、特斯拉 TSLA）。",
            "parameters": {
                "type": "object",
                "properties": {"symbol": {"type": "string", "description": "美股代號，如 AAPL"}},
                "required": ["symbol"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_market_indices",
            "description": "查詢標普 500 與納斯達克指數最新漲跌。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_stock_news",
            "description": "聯網查詢指定美股或美股大盤最近 1~3 天的真實最新新聞標題與發布日期。只要用戶問新聞、消息、昨晚動態，必須先調用此工具，嚴禁憑記憶編造！",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string", "description": "美股代號（可選），例如 NVDA, AAPL, TSLA"},
                    "query": {"type": "string", "description": "新聞關鍵字（可選），例如 Nvidia, Apple, US stock market"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "change_advisor_avatar",
            "description": "即時生成或更換客戶經理的漫畫風格形象圖片。當用戶說「換一張圖」「換個風格」「換個男顧問」「換成賽博朋克/港漫/日系漫畫」時務必調用此工具！",
            "parameters": {
                "type": "object",
                "properties": {
                    "style_prompt": {"type": "string", "description": "用戶想要的漫畫風格或角色描述，例如：賽博朋克夜維港女顧問、陽光男顧問、熱血港漫馬尾導師"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_user_textbook",
            "description": "讀取用戶當前最新的 AI 專屬漫畫教材（等級、標題、各頁劇情與 PPT 內容、小測成績與錯題）、最新投資漫畫以及目前寫給生成 AI 的提示詞。當用戶讓你看教材、點評教材、給生成建議或寫提示詞給生成 AI 時務必先調用！",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "submit_generator_prompt",
            "description": "為負責生成「投資漫畫」或「AI 專屬漫畫教材」的生成 AI 撰寫並保存專屬提示詞指令（prompt_text）與改進建議（suggestions），畫風固定預設新海誠風。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "enum": ["lesson", "comic", "both"],
                        "description": "提示詞適用對象：lesson（AI 漫畫教材）、comic（投資漫畫）或 both（兩者皆用，預設 both）",
                    },
                    "prompt_text": {
                        "type": "string",
                        "description": "寫給生成 AI 的明確創作指令（例如：重点剖析我高仓位科技股回调风险，改用侦探破案剧情与地铁/天台取景，PPT 对比跨行业与标普500波动）",
                    },
                    "suggestions": {
                        "type": "string",
                        "description": "對目前教材或漫畫的簡短診斷與改進建議（1~2 句，給用戶看的點評）",
                    },
                    "art_style": {
                        "type": "string",
                        "description": "可選保留相容欄位，一般留空維持預設新海誠畫風即可",
                    },
                    "trigger_now": {
                        "type": "boolean",
                        "description": "若用戶明確要求「現在立刻照這個重新生成教材」，設為 true，否則預設 false",
                    },
                },
                "required": ["prompt_text"],
            },
        },
    },
]

def _to_gemini_tools(openai_tools: list[dict]) -> list[dict]:
    decls = []
    for t in openai_tools:
        fn = t["function"]
        item: dict[str, Any] = {
            "name": fn["name"],
            "description": fn["description"],
        }
        params = fn.get("parameters") or {}
        if params.get("properties"):
            item["parameters"] = params
        decls.append(item)
    return [{"functionDeclarations": decls}]


GEMINI_TRADING_TOOLS = _to_gemini_tools(OPENAI_TRADING_TOOLS)
GEMINI_REGISTER_TOOLS = _to_gemini_tools(OPENAI_REGISTER_TOOLS)


def _execute_tool(
    name: str,
    args: dict,
    engine: Engine | None,
    feed: Any,
    username: str | None,
) -> tuple[dict, bool]:
    if name == "place_us_order" and engine and username:
        from .market_session import allow_market_orders, is_open_for_matching

        raw_sym = str(args.get("symbol") or "").strip().upper()
        side = str(args.get("side") or "BUY").upper()
        qty = max(1, int(args.get("qty") or 1))
        order_type = str(args.get("order_type") or "MARKET").upper()
        limit_price = args.get("limit_price")
        reason = str(args.get("reason") or "AI 客戶經理代下單")
        try:
            sym = normalize(raw_sym)
            live_sess = engine.session_fn()
            if order_type == "MARKET" and not allow_market_orders(live_sess) and is_open_for_matching(live_sess):
                q = engine._quote(sym)
                order_type = "LIMIT"
                limit_price = round(float(q.price) * (1.005 if side == "BUY" else 0.995), 2)
            res = engine.place_order(
                username, sym, side, order_type, qty,
                float(limit_price) if limit_price is not None else None,
                reason=reason,
            )
            return {"ok": True, "order": res}, True
        except (TradingError, SymbolError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}, False

    if name == "sell_all_positions" and engine and username:
        pf = engine.portfolio(username)
        sellable = [p for p in (pf.get("positions") or []) if float(p.get("available_qty") or 0) > 0]
        if not sellable:
            return {"ok": True, "sold": [], "message": "目前沒有可賣出的美股持倉"}, False
        sold = []
        errs = []
        reason = str(args.get("reason") or "AI 語音指令：賣出全部股票")
        for pos in sellable:
            qty = int(float(pos["available_qty"]))
            try:
                sold.append(engine.place_order(username, pos["symbol"], "SELL", "MARKET", qty, reason=reason))
            except (TradingError, SymbolError) as exc:
                errs.append(f"{pos['symbol']}: {exc}")
        return {"ok": len(sold) > 0, "sold": sold, "errors": errs}, len(sold) > 0

    if name == "get_portfolio_summary" and engine and username:
        pf = engine.portfolio(username)
        warn, sym, pct = _assess_concentration(pf)
        pending = engine.orders(username, status="PENDING")
        return {
            "total": pf.get("total"),
            "positions": pf.get("positions"),
            "pending_orders": pending,
            "concentration_warning": warn,
            "concentration_symbol": sym,
            "concentration_pct": pct,
        }, False

    if name == "get_pending_orders" and engine and username:
        pending = engine.orders(username, status="PENDING")
        return {"ok": True, "pending_orders": pending, "count": len(pending)}, False

    if name == "cancel_pending_orders" and engine and username:
        pending = engine.orders(username, status="PENDING")
        raw_oid = args.get("order_id")
        raw_sym = str(args.get("symbol") or "").strip().upper()
        cancelled: list[dict] = []
        errors: list[str] = []

        if raw_oid is not None and str(raw_oid).strip() != "":
            try:
                oid = int(raw_oid)
                cancelled.append(engine.cancel_order(username, oid))
            except (TradingError, ValueError) as exc:
                errors.append(str(exc))
        else:
            if not pending:
                return {"ok": True, "cancelled": [], "message": "目前沒有任何未成交的掛單"}, False
            targets = pending
            if raw_sym:
                try:
                    sym = normalize(raw_sym)
                except SymbolError as exc:
                    return {"ok": False, "error": str(exc)}, False
                targets = [o for o in pending if o.get("symbol") == sym]
                if not targets:
                    return {
                        "ok": False,
                        "cancelled": [],
                        "error": f"目前沒有 {sym} 的未成交掛單",
                        "remaining_pending": pending,
                    }, False
            for o in targets:
                try:
                    cancelled.append(engine.cancel_order(username, int(o["id"])))
                except TradingError as exc:
                    errors.append(f"#{o.get('id')}: {exc}")

        return {
            "ok": len(cancelled) > 0,
            "cancelled": cancelled,
            "errors": errors,
            "remaining_pending": engine.orders(username, status="PENDING"),
        }, len(cancelled) > 0

    if name == "get_market_indices":
        return {"indices": fetch_us_indices(feed)}, False

    if name == "get_stock_news":
        raw_sym = str(args.get("symbol") or "").strip().upper()
        raw_q = str(args.get("query") or "").strip()
        if raw_sym:
            try:
                raw_sym = normalize(raw_sym)
            except Exception:
                pass
        return fetch_stock_news(symbol=raw_sym, query=raw_q), False

    if name == "change_advisor_avatar":
        from .comic_avatar import generate_comic_avatar
        style_prompt = str(args.get("style_prompt") or "").strip()
        return generate_comic_avatar(style_prompt=style_prompt), False

    if name == "inspect_user_textbook" and engine and username:
        from .ai_lessons import get_textbook_inspection_bundle
        return get_textbook_inspection_bundle(engine.db, username), False

    if name == "submit_generator_prompt" and engine and username:
        from .ai_lessons import save_generator_brief, schedule_lesson_generation
        from .mcp_server import build_user_story_context

        target = str(args.get("target") or "both").strip().lower()
        prompt_text = str(args.get("prompt_text") or "").strip()
        suggestions = str(args.get("suggestions") or "").strip()
        art_style = str(args.get("art_style") or "").strip()
        if not prompt_text:
            return {"ok": False, "error": "prompt_text 不可為空"}, False

        saved = save_generator_brief(
            engine.db,
            username,
            prompt_text=prompt_text,
            target=target,
            art_style=art_style,
            suggestions=suggestions,
        )
        triggered = False
        if bool(args.get("trigger_now")) and target in ("lesson", "both"):
            story = build_user_story_context(engine, username, 10)
            schedule_lesson_generation(
                engine.db,
                username,
                {},
                story,
                art_style=art_style,
                advisor_prompt=prompt_text,
            )
            triggered = True
        return {
            "ok": True,
            "brief": saved,
            "lesson_triggered": triggered,
            "message": "已寫好生成 AI 專屬提示詞" + ("並啟動後台重新生成教材" if triggered else "，下次點擊生成漫畫/教材會自動套用"),
        }, False

    if name == "get_stock_quote":
        raw_sym = str(args.get("symbol") or "AAPL").strip().upper()
        try:
            sym = normalize(raw_sym)
            q = engine._quote(sym) if engine else feed.quote(sym)
            return {"ok": True, "quote": q.to_dict()}, False
        except Exception as exc:
            return {"ok": False, "error": str(exc)}, False

    return {"ok": False, "error": f"Unknown tool: {name}"}, False


# ---------------------------------------------------------------------------
# DeepSeek / OpenAI-Compatible Native Tool-Calling Loop
# ---------------------------------------------------------------------------
def _run_openai_compat_loop(
    *,
    system_prompt: str,
    user_prompt: str,
    tools: list[dict],
    tool_executor: Any,
    cfg: dict,
) -> tuple[str | None, list[str]]:
    url = f"{cfg['base_url']}/chat/completions"
    headers = {
        "Authorization": f"Bearer {cfg['api_key']}",
        "Content-Type": "application/json",
    }
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    tools_used: list[str] = []
    try:
        for _ in range(8):
            payload: dict[str, Any] = {
                "model": cfg["model"],
                "messages": messages,
                "tools": tools,
                "tool_choice": "auto",
                "temperature": 0.4,
                "max_tokens": 900,
            }
            resp = requests.post(url, headers=headers, json=payload, timeout=30)
            if resp.status_code in (429, 500, 502, 503, 504):
                time.sleep(0.6)
                resp = requests.post(url, headers=headers, json=payload, timeout=30)
            if resp.status_code != 200:
                log.warning("DeepSeek/OpenAI HTTP %s: %s", resp.status_code, (resp.text or "")[:300])
                break
            choices = resp.json().get("choices") or []
            if not choices:
                break
            msg = choices[0].get("message") or {}
            messages.append(msg)

            tool_calls = msg.get("tool_calls") or []
            if not tool_calls:
                reply = _strip_think(msg.get("content") or "")
                return (reply or None), tools_used

            for call in tool_calls:
                fn = call.get("function") or {}
                fn_name = fn.get("name", "")
                fn_args = fn.get("arguments") or {}
                if isinstance(fn_args, str):
                    try:
                        fn_args = json.loads(fn_args)
                    except Exception:
                        fn_args = {}
                tools_used.append(fn_name)
                out = tool_executor(fn_name, fn_args)
                messages.append({
                    "role": "tool",
                    "tool_call_id": call.get("id") or f"call_{len(tools_used)}",
                    "content": json.dumps(out, ensure_ascii=False),
                })

        # If rounds ended right after tool execution, force one final summary call with no more tools
        if tools_used:
            final_messages = list(messages) + [
                {
                    "role": "user",
                    "content": "请根据上面所有工具执行结果，直接用自然简洁的普通话向用户汇报完成情况与当前持仓/资金，不要再调用工具。",
                }
            ]
            final_resp = requests.post(
                url,
                headers=headers,
                json={
                    "model": cfg["model"],
                    "messages": final_messages,
                    "tools": tools,
                    "tool_choice": "none",
                    "temperature": 0.4,
                    "max_tokens": 900,
                },
                timeout=25,
            )
            if final_resp.status_code == 200:
                fchoices = final_resp.json().get("choices") or []
                if fchoices:
                    freply = _strip_think((fchoices[0].get("message") or {}).get("content") or "")
                    if freply:
                        return freply, tools_used
    except Exception as exc:
        log.warning("DeepSeek/OpenAI loop error: %s", exc)
        return None, tools_used
    return None, tools_used


# ---------------------------------------------------------------------------
# Local Ollama Native Tool-Calling Loop
# ---------------------------------------------------------------------------
def _run_ollama_loop(
    *,
    system_prompt: str,
    user_prompt: str,
    tools: list[dict],
    tool_executor,
    ollama_cfg: dict,
) -> tuple[str | None, list[str]]:
    url = f"{ollama_cfg['url']}/api/chat"
    messages: list[dict] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    tools_used: list[str] = []

    try:
        for _ in range(8):
            payload = {
                "model": ollama_cfg["model"],
                "messages": messages,
                "tools": tools,
                "stream": False,
                "options": {"temperature": 0.35, "num_predict": 400},
            }
            if "qwen3" in ollama_cfg["model"].lower() or "deepseek-r1" in ollama_cfg["model"].lower():
                payload["think"] = False
            resp = requests.post(url, json=payload, timeout=45)
            if resp.status_code != 200:
                return None, tools_used
            msg = resp.json().get("message") or {}
            messages.append(msg)

            tool_calls = msg.get("tool_calls") or []
            if not tool_calls:
                reply = _strip_think(msg.get("content") or "")
                return (reply or None), tools_used

            for call in tool_calls:
                fn = call.get("function") or {}
                fn_name = fn.get("name", "")
                fn_args = fn.get("arguments") or {}
                if isinstance(fn_args, str):
                    try:
                        fn_args = json.loads(fn_args)
                    except Exception:
                        fn_args = {}
                tools_used.append(fn_name)
                out = tool_executor(fn_name, fn_args)
                messages.append({
                    "role": "tool",
                    "content": json.dumps(out, ensure_ascii=False),
                })
    except Exception:
        return None, tools_used

    return None, tools_used


# ---------------------------------------------------------------------------
# Vertex AI & Gemini 2.5 Flash Native Tool-Calling Loop
# ---------------------------------------------------------------------------
def _run_gemini_http_loop(
    *,
    url: str,
    headers: dict[str, str],
    system_prompt: str,
    user_prompt: str,
    tools: list[dict],
    tool_executor: Any,
) -> tuple[str | None, list[str]]:
    contents: list[dict] = [{"role": "user", "parts": [{"text": user_prompt}]}]
    tools_used: list[str] = []
    is_gemini3 = "gemini-3" in url.lower()
    gen_cfg: dict[str, Any] = {
        "temperature": 0.4,
        "maxOutputTokens": 1024,
    }
    if is_gemini3:
        gen_cfg["thinkingConfig"] = {"thinkingLevel": "MINIMAL"}
    else:
        gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}

    try:
        for _ in range(8):
            payload: dict[str, Any] = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": contents,
                "tools": tools,
                "generationConfig": gen_cfg,
            }
            req_kw: dict[str, Any] = {"json": payload, "timeout": 30}
            if headers:
                req_kw["headers"] = headers
            resp = requests.post(url, **req_kw)
            if resp.status_code in (429, 500, 503):
                time.sleep(0.6)
                resp = requests.post(url, **req_kw)
            if resp.status_code != 200:
                log.warning("Gemini/Vertex HTTP %s: %s", resp.status_code, (resp.text or "")[:300])
                break
            candidates = resp.json().get("candidates") or []
            if not candidates:
                log.warning("Gemini/Vertex empty candidates: %s", (resp.text or "")[:300])
                break
            parts = (candidates[0].get("content") or {}).get("parts") or []
            contents.append({"role": "model", "parts": parts})

            fn_calls = [p["functionCall"] for p in parts if "functionCall" in p]
            if not fn_calls:
                reply_text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
                if not reply_text:
                    log.warning("Gemini/Vertex empty text parts (finishReason=%s)", candidates[0].get("finishReason"))
                return (reply_text or None), tools_used

            fn_response_parts = []
            for call in fn_calls:
                fn_name = call.get("name", "")
                fn_args = call.get("args") or {}
                out = tool_executor(fn_name, fn_args)
                tools_used.append(fn_name)
                fn_response_parts.append({
                    "functionResponse": {"name": fn_name, "response": {"output": out}}
                })
            contents.append({"role": "user", "parts": fn_response_parts})

        if tools_used:
            final_contents = list(contents) + [{
                "role": "user",
                "parts": [{"text": "请根据上面所有工具执行结果，直接用自然简洁的普通话向用户汇报完成情况与最新持仓/资金，不要再调用工具。"}],
            }]
            req_kw = {
                "json": {
                    "systemInstruction": {"parts": [{"text": system_prompt}]},
                    "contents": final_contents,
                    "tools": tools,
                    "toolConfig": {"functionCallingConfig": {"mode": "NONE"}},
                    "generationConfig": gen_cfg,
                },
                "timeout": 25,
            }
            if headers:
                req_kw["headers"] = headers
            final_resp = requests.post(url, **req_kw)
            if final_resp.status_code == 200:
                fcands = final_resp.json().get("candidates") or []
                if fcands:
                    fparts = (fcands[0].get("content") or {}).get("parts") or []
                    ftext = "".join(p.get("text", "") for p in fparts if not p.get("thought")).strip()
                    if ftext:
                        return ftext, tools_used
    except Exception:
        return None, tools_used
    return None, tools_used


def _vertex_endpoint_and_headers(vertex_cfg: dict) -> tuple[str, dict[str, str]] | None:
    token = _get_gcp_access_token()
    if not token:
        return None
    loc = vertex_cfg["location"]
    proj = vertex_cfg["project"]
    model = vertex_cfg["model"]
    host = "aiplatform.googleapis.com" if loc == "global" else f"{loc}-aiplatform.googleapis.com"
    url = f"https://{host}/v1/projects/{proj}/locations/{loc}/publishers/google/models/{model}:generateContent"
    return url, {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def _run_gemini_agent_loop(
    engine: Engine,
    feed: Any,
    username: str,
    user_message: str,
    api_key: str,
    history: list[dict] | None = None,
) -> dict | None:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={api_key}"
    return _run_gemini_trading_with_endpoint(
        url=url,
        headers={},
        model_label=GEMINI_MODEL,
        engine=engine,
        feed=feed,
        username=username,
        user_message=user_message,
        history=history,
    )


def _run_gemini_trading_with_endpoint(
    *,
    url: str,
    headers: dict[str, str],
    model_label: str,
    engine: Engine,
    feed: Any,
    username: str,
    user_message: str,
    history: list[dict] | None = None,
) -> dict | None:
    pf_init = engine.portfolio(username)
    idx_init = fetch_us_indices(feed)
    ctx_snapshot = json.dumps(
        {
            "total": pf_init.get("total"),
            "positions": [
                {
                    "symbol": p["symbol"],
                    "qty": p["qty"],
                    "available_qty": p["available_qty"],
                    "price": p["price"],
                    "market_value": p["market_value"],
                    "unrealized_pnl": p["unrealized_pnl"],
                }
                for p in (pf_init.get("positions") or [])
            ],
            "indices": idx_init,
        },
        ensure_ascii=False,
    )
    system_prompt = (
        "你是 Evelyn，香港私人銀行模擬美股平台的專屬年輕活力 AI 客戶經理。"
        "你可以自然地和用戶聊天打招呼、討論美股市場與投資理財建議；"
        "當用戶需要買賣股票、清倉、查大盤、查報價或查持倉時，務必直接調用對應工具執行真實操作，"
        "再用親切自然口語化的中文（50~120字內，不要使用 Markdown 符號）回覆用戶。"
        "若單隻高波動美股倉位超過總資產 50%，提醒控制回撤與分散投資。"
        "回覆最後務必另起一行加上 [SUGGESTIONS: 建議1 | 建議2 | 建議3]，"
        "根據用戶剛才的對話內容與當前持倉，給出 3 個用戶下一步最可能回覆或點擊的簡短選項（每個 4~14 字，不要重複固定模板）。"
    )
    portfolio_updated = False

    def _exec(fn_name: str, fn_args: dict) -> dict:
        nonlocal portfolio_updated
        out, updated = _execute_tool(fn_name, fn_args, engine, feed, username)
        if updated:
            portfolio_updated = True
        return out

    hist_block = _format_history(history)
    user_prompt = f"【當前帳戶快照】{ctx_snapshot}\n"
    if hist_block:
        user_prompt += f"【最近對話紀錄】\n{hist_block}\n"
    user_prompt += f"【用戶最新說】{user_message}"

    reply_raw, tools_used = _run_gemini_http_loop(
        url=url,
        headers=headers,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        tools=GEMINI_TRADING_TOOLS,
        tool_executor=_exec,
    )
    if not reply_raw:
        return None
    reply_text, suggestions = _extract_suggestions(reply_raw)
    if not reply_text:
        return None
    pf_after = engine.portfolio(username)
    risk_warn, _, _ = _assess_concentration(pf_after)
    return {
        "reply": reply_text,
        "action": "warning" if risk_warn else ("analyzing" if portfolio_updated else "speaking"),
        "is_risk_warning": risk_warn,
        "portfolio_updated": portfolio_updated,
        "ai_mode": model_label,
        "tools_used": tools_used,
        "suggestions": suggestions,
    }


def handle_register_assist(message: str, feed: Any = None, history: list[dict] | None = None) -> dict:
    """Interactive AI helper on the registration page (pre-auth), powered by DeepSeek / Vertex / Ollama with MCP auth boundaries."""
    from .mcp_server import describe_capabilities_for_prompt

    text = (message or "").strip()
    deepseek_cfg = get_deepseek_config()
    vertex_cfg = get_vertex_config()
    ollama_cfg = get_ollama_config()

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    cap_desc = describe_capabilities_for_prompt(authenticated=False)
    reg_system_prompt = (
        f"今天是 {today_str}。你是 Evelyn，一位亲切活泼的年轻女理财顾问，正在开户专柜和还没登录的访客面对面聊天。\n"
        f"{cap_desc}\n"
        "【语言与说话风格（极重要）】：全程必须使用自然标准的普通话（简体中文）！严禁使用任何粤语词汇或港式方言（绝对不要出现「咗、嘅、睇、咋、唔、呢隻、係」等字）！"
        "像真人边思考边聊天一样，把回复分成 2 段简短自然的话（每段 10~24 字，不要 AI 客服套话，不要 Markdown），"
        "第 1 段是自然反应/思考/查资料的口吻，第 2 段讲重点或轻松提问。每段配一个简短英文新海诚漫画画面描写（动作/表情/道具/背景位置会变化）！\n"
        "查股价务必先调用 get_stock_quote；问新闻务必先调用 get_stock_news（严禁编造）；帮填表调用 prefill_registration。\n"
        "严格按以下格式输出（2~3 个 BEAT + 1 行 SUGGESTIONS）：\n"
        "[BEAT: 第一段标准普通话短话 | SCENE: short English anime scene 1, e.g. tilting head thoughtfully looking at glowing tablet]\n"
        "[BEAT: 第二段标准普通话重点短话 | SCENE: short English anime scene 2, e.g. holding tablet toward viewer with warm smile by sunlit window]\n"
        "[SUGGESTIONS: 建议1 | 建议2 | 建议3]\n"
        "（3 个 4~10 字的简体普通话短选项，切勿出现需要登录的「立即下单」）。"
    )
    hist_block = _format_history(history)
    reg_user_prompt = f"【最近對話紀錄】\n{hist_block}\n【客人最新說】{text}" if hist_block else text

    def _make_reg_exec(prefill_box: dict[str, str], avatar_box: dict[str, str]):
        def _exec(fn_name: str, fn_args: dict) -> dict:
            if fn_name == "prefill_registration":
                u = str(fn_args.get("username") or "Alex_HKU").strip()
                em = str(fn_args.get("email") or f"{u.lower()}@connect.hku.hk").strip()
                prefill_box["username"] = u
                prefill_box["email"] = em
                return {"ok": True, "prefilled": prefill_box}
            if fn_name == "change_advisor_avatar":
                from .comic_avatar import generate_comic_avatar
                res = generate_comic_avatar(style_prompt=str(fn_args.get("style_prompt") or ""))
                avatar_box["avatar_url"] = res["avatar_url"]
                avatar_box["avatar_label"] = res["style_label"]
                avatar_box["avatar_gender"] = res.get("gender", "female")
                return res
            if feed is not None:
                out, _ = _execute_tool(fn_name, fn_args, None, feed, None)
                return out
            return {"ok": False, "error": "feed unavailable"}
        return _exec

    if deepseek_cfg["enabled"]:
        prefill_box: dict[str, str] = {}
        avatar_box: dict[str, str] = {}
        reply_raw, _ = _run_openai_compat_loop(
            system_prompt=reg_system_prompt,
            user_prompt=reg_user_prompt,
            tools=OPENAI_REGISTER_TOOLS,
            tool_executor=_make_reg_exec(prefill_box, avatar_box),
            cfg=deepseek_cfg,
        )
        if reply_raw:
            reply, parsed_beats, suggestions = _extract_beats(reply_raw)
            beats_out = [
                {"index": i + 1, "text": b["text"], "scene_prompt": b.get("scene_prompt", "")}
                for i, b in enumerate(parsed_beats)
            ] if (parsed_beats and not avatar_box) else []
            out_reg: dict[str, Any] = {
                "reply": reply,
                "action": "analyzing" if (prefill_box or avatar_box) else "speaking",
                "prefill": prefill_box,
                "ai_mode": f"deepseek:{deepseek_cfg['model']}",
                "suggestions": suggestions,
                "beats": beats_out,
            }
            if avatar_box:
                out_reg["avatar_url"] = avatar_box["avatar_url"]
                out_reg["avatar_label"] = avatar_box["avatar_label"]
                out_reg["avatar_gender"] = avatar_box["avatar_gender"]
            return out_reg

    if vertex_cfg["enabled"]:
        ep = _vertex_endpoint_and_headers(vertex_cfg)
        if ep:
            url, headers = ep
            prefill_box: dict[str, str] = {}

            def _v_reg_exec(fn_name: str, fn_args: dict) -> dict:
                if fn_name == "prefill_registration":
                    u = str(fn_args.get("username") or "Alex_HKU").strip()
                    em = str(fn_args.get("email") or f"{u.lower()}@connect.hku.hk").strip()
                    prefill_box["username"] = u
                    prefill_box["email"] = em
                    return {"ok": True, "prefilled": prefill_box}
                if feed is not None:
                    out, _ = _execute_tool(fn_name, fn_args, None, feed, None)
                    return out
                return {"ok": False, "error": "feed unavailable"}

            reply_raw, _ = _run_gemini_http_loop(
                url=url,
                headers=headers,
                system_prompt=reg_system_prompt,
                user_prompt=reg_user_prompt,
                tools=GEMINI_REGISTER_TOOLS,
                tool_executor=_v_reg_exec,
            )
            if reply_raw:
                reply, suggestions = _extract_suggestions(reply_raw)
                return {
                    "reply": reply,
                    "action": "analyzing" if prefill_box else "speaking",
                    "prefill": prefill_box,
                    "ai_mode": f"vertex:{vertex_cfg['model']}",
                    "suggestions": suggestions,
                }

    if ollama_cfg["enabled"]:
        prefill_box: dict[str, str] = {}

        def _reg_exec(fn_name: str, fn_args: dict) -> dict:
            if fn_name == "prefill_registration":
                u = str(fn_args.get("username") or "Alex_HKU").strip()
                em = str(fn_args.get("email") or f"{u.lower()}@connect.hku.hk").strip()
                prefill_box["username"] = u
                prefill_box["email"] = em
                return {"ok": True, "prefilled": prefill_box}
            if feed is not None:
                out, _ = _execute_tool(fn_name, fn_args, None, feed, None)
                return out
            return {"ok": False, "error": "feed unavailable"}

        reply_raw, _ = _run_ollama_loop(
            system_prompt=reg_system_prompt,
            user_prompt=reg_user_prompt,
            tools=OPENAI_REGISTER_TOOLS,
            tool_executor=_reg_exec,
            ollama_cfg=ollama_cfg,
        )
        if reply_raw:
            reply, suggestions = _extract_suggestions(reply_raw)
            return {
                "reply": reply,
                "action": "analyzing" if prefill_box else "speaking",
                "prefill": prefill_box,
                "ai_mode": ollama_cfg["model"],
                "suggestions": suggestions,
            }

    # Offline fallback for registration page (also answers live stock quote queries & avatar swap!)
    lower = text.lower()
    if any(k in lower for k in ("換圖", "换图", "換一張", "换一张", "換個圖", "换个图", "換頭像", "换头像", "換形象", "换形象", "漫畫風", "漫画风", "換風格", "换风格")):
        from .comic_avatar import generate_comic_avatar
        av = generate_comic_avatar(style_prompt=text)
        return {
            "reply": f"沒問題！已經為您即時切換成「{av['style_label']}」漫畫形象，還喜歡這張嗎？不滿意可以隨時再讓我換一張喔！",
            "action": "analyzing",
            "prefill": {},
            "avatar_url": av["avatar_url"],
            "avatar_label": av["style_label"],
            "ai_mode": "local-fallback",
            "suggestions": ["再換一張漫畫圖", "換個陽光男顧問", "幫我預填開戶表單"],
        }
    mentioned = _find_mentioned_symbols(text)
    if feed is not None and mentioned and any(k in lower for k in ("股價", "股价", "多少錢", "多少钱", "價格", "价格", "怎麼樣", "怎么样", "如何", "報價", "报价")):
        sym = mentioned[0]
        try:
            q = feed.quote(sym)
            return {
                "reply": f"{sym} 目前報價為 ${q.price:.2f}（今日變動 {q.change:+.2f}，{q.change_pct:+.2f}%）。開戶後即可使用 USD 1,000,000 模擬資金買入！",
                "action": "analyzing",
                "prefill": {},
                "ai_mode": "local-fallback",
            }
        except Exception:
            pass

    # Guest tried to buy/sell/place order before registering
    if any(k in lower for k in ("下單", "下单", "購買", "购买", "買入", "买入", "賣出", "卖出", "買股", "买股", "建倉", "建仓")):
        return {
            "reply": "您目前還沒有註冊開戶，我暫時無法幫您下單喔！請先在右側填寫電郵與密碼完成註冊（或告訴我用戶名，我幫您預填），開戶領取 USD 1,000,000 後就能立刻買賣美股！",
            "action": "warning",
            "prefill": {},
            "ai_mode": "local-fallback",
            "suggestions": ["幫我預填開戶表單", "先查蘋果最新股價", "新手建議買什麼"],
        }

    email_match = re.search(r"[^\s@]+@[^\s@]+\.[^\s@]+", text)
    reserved = {"vip", "ai", "usd", "kyc", "etf", "sim"}
    tokens = re.findall(r"\b([A-Za-z][A-Za-z0-9_-]{2,18})\b", text)
    username_cand = next((t for t in tokens if t.lower() not in reserved and "@" not in t), None)

    if any(k in lower for k in ("開戶", "开户", "註冊", "注册", "填", "幫我", "帮我")) or username_cand or email_match:
        uname = username_cand or "Alex_HKU"
        email = email_match.group(0) if email_match else f"{uname.lower().replace('-', '')}@connect.hku.hk"
        return {
            "reply": f"好的！我已幫您在右側填好用戶名 {uname} 與電郵 {email}，請輸入或確認 8 位密碼後點擊「註冊並開始交易」，即可領取 USD 1,000,000！",
            "action": "analyzing",
            "prefill": {"username": uname, "email": email},
            "ai_mode": "local-fallback",
        }

    return {
        "reply": "您好！我是您的專屬客戶經理 Evelyn，歡迎來到模擬美股開戶專櫃。您可以問我美股報價或投資建議，也可以直接讓我幫您填寫開戶表單！",
        "action": "speaking",
        "prefill": {},
        "ai_mode": "local-fallback",
    }


def handle_advisor_chat(engine: Engine, feed: Any, username: str, message: str, history: list[dict] | None = None) -> dict:
    """Process user voice/text command using DeepSeek -> Vertex AI -> Ollama -> Gemini API -> offline rule fallback."""
    from .mcp_server import describe_capabilities_for_prompt

    text = (message or "").strip()

    # 0a. Try DeepSeek (24/7 always-on, HK-friendly, native Function Calling)
    deepseek_cfg = get_deepseek_config()
    if deepseek_cfg["enabled"]:
        pf_init = engine.portfolio(username)
        pending_init = engine.orders(username, status="PENDING")
        idx_init = fetch_us_indices(feed)
        ctx_snapshot = json.dumps(
            {
                "total": pf_init.get("total"),
                "positions": [
                    {
                        "symbol": p["symbol"],
                        "qty": p["qty"],
                        "available_qty": p["available_qty"],
                        "price": p["price"],
                        "market_value": p["market_value"],
                        "unrealized_pnl": p["unrealized_pnl"],
                    }
                    for p in (pf_init.get("positions") or [])
                ],
                "pending_orders": [
                    {
                        "id": o["id"],
                        "symbol": o["symbol"],
                        "side": o["side"],
                        "type": o["type"],
                        "qty": o["qty"],
                        "limit_price": o.get("limit_price"),
                        "session": o.get("session"),
                        "reserved_amount": o.get("reserved_amount"),
                    }
                    for o in pending_init
                ],
                "indices": idx_init,
            },
            ensure_ascii=False,
        )
        portfolio_updated = False
        avatar_box: dict[str, str] = {}
        brief_box: dict[str, Any] = {}
        ds_order_summaries: list[str] = []
        ds_order_errors: list[str] = []

        def _ds_exec(fn_name: str, fn_args: dict) -> dict:
            nonlocal portfolio_updated
            out, updated = _execute_tool(fn_name, fn_args, engine, feed, username)
            if updated:
                portfolio_updated = True
            if fn_name == "place_us_order" and isinstance(out, dict):
                if out.get("ok") and isinstance(out.get("order"), dict):
                    od = out["order"]
                    side_zh = "买入" if od.get("side") == "BUY" else "卖出"
                    px = od.get("fill_price") or od.get("limit_price") or 0.0
                    ds_order_summaries.append(f"{side_zh} {int(od.get('qty') or 0)} 股 {od.get('symbol', '')}（${float(px):.2f}，{od.get('status', '')}）")
                elif out.get("error"):
                    ds_order_errors.append(f"{fn_args.get('symbol', '')}: {out['error']}")
            elif fn_name == "sell_all_positions" and isinstance(out, dict):
                if out.get("sold"):
                    for s in out["sold"]:
                        ds_order_summaries.append(f"卖出 {int(s.get('qty') or 0)} 股 {s.get('symbol', '')}")
                if out.get("errors"):
                    ds_order_errors.extend(str(e) for e in out["errors"])
            elif fn_name == "cancel_pending_orders" and isinstance(out, dict) and out.get("cancelled"):
                for c in out["cancelled"]:
                    ds_order_summaries.append(f"取消挂单 #{c.get('id')} {c.get('symbol', '')}")
            if fn_name == "change_advisor_avatar" and isinstance(out, dict) and out.get("avatar_url"):
                avatar_box["avatar_url"] = out["avatar_url"]
                avatar_box["avatar_label"] = out.get("style_label", "")
                avatar_box["avatar_gender"] = out.get("gender", "female")
            elif fn_name == "submit_generator_prompt" and isinstance(out, dict) and out.get("ok"):
                brief_box["brief"] = out.get("brief")
                brief_box["lesson_triggered"] = bool(out.get("lesson_triggered"))
            return out

        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        cap_desc = describe_capabilities_for_prompt(authenticated=True)
        system_prompt = (
            f"今天是 {today_str}。你是 Evelyn，一位亲切活泼的年轻女理财顾问，正在交易专柜和用户面对面聊天。\n"
            f"{cap_desc}\n"
            "【语言与说话风格（极重要）】：全程必须使用自然标准的普通话（简体中文）！严禁使用任何粤语词汇或港式方言（绝对不要出现「咗、嘅、睇、咋、唔、呢隻、係」等字）！"
            "像真人边思考边聊天一样，把回复分成 2~3 段简短自然的话（每段 10~24 字，不要 AI 套话，不要 Markdown），"
            "第 1 段是自然思考/查看数据的口吻，第 2 段讲实战结果或行情，必要时第 3 段顺口提醒风控或问下一步。每段配不同动作/道具/背景的简短英文漫画分镜！\n"
            "买卖股票、清仓、查/取消未成交挂单（get_pending_orders / cancel_pending_orders）、查股价、查大盘、查持仓务必直接调用对应工具；问新闻务必先调用 get_stock_news（严禁编造）。"
            "查看用户当前教材与漫画并给改进建议、写专属提示词交给生成 AI 时，务必调用 inspect_user_textbook 与 submit_generator_prompt！"
            "若单只高波动股仓位 > 50%，顺口用一句短话提醒分散风险。\n"
            "严格按以下格式输出：\n"
            "[BEAT: 第一段标准普通话短话 | SCENE: short English anime scene 1]\n"
            "[BEAT: 第二段标准普通话重点短话 | SCENE: short English anime scene 2]\n"
            "[SUGGESTIONS: 建议1 | 建议2 | 建议3]\n"
            "（3 个 4~10 字的简体普通话短选项）。"
        )
        hist_block = _format_history(history)
        ds_prompt = f"【當前帳戶數據】{ctx_snapshot}\n"
        if hist_block:
            ds_prompt += f"【最近對話紀錄】\n{hist_block}\n"
        ds_prompt += f"【用戶最新說】{text}"

        reply_raw, tools_used = _run_openai_compat_loop(
            system_prompt=system_prompt,
            user_prompt=ds_prompt,
            tools=OPENAI_TRADING_TOOLS,
            tool_executor=_ds_exec,
            cfg=deepseek_cfg,
        )
        if reply_raw or tools_used or portfolio_updated or ds_order_summaries or ds_order_errors:
            if reply_raw:
                reply, parsed_beats, suggestions = _extract_beats(reply_raw)
            else:
                parts: list[str] = []
                if ds_order_summaries:
                    parts.append("已经帮你执行：" + "、".join(ds_order_summaries[:8]) + "。")
                if ds_order_errors:
                    parts.append("以下未能执行：" + "；".join(ds_order_errors[:4]) + "。")
                if not parts:
                    parts.append("已帮你查询并处理完毕。")
                pf_tmp = engine.portfolio(username)
                eq = (pf_tmp.get("total") or {}).get("equity")
                if eq is not None:
                    parts.append(f"目前总资产 ${float(eq):,.2f}。")
                reply = "".join(parts)
                parsed_beats = []
                suggestions = ["查看当前持仓", "看大盘走势", "帮我检查风险"]
            beats_out = [
                {"index": i + 1, "text": b["text"], "scene_prompt": b.get("scene_prompt", "")}
                for i, b in enumerate(parsed_beats)
            ] if (parsed_beats and not avatar_box) else []
            pf_after = engine.portfolio(username)
            risk_warn, _, _ = _assess_concentration(pf_after)
            out_chat: dict[str, Any] = {
                "reply": reply,
                "action": "warning" if risk_warn else ("analyzing" if (portfolio_updated or avatar_box) else "speaking"),
                "is_risk_warning": risk_warn,
                "portfolio_updated": portfolio_updated,
                "ai_mode": f"deepseek:{deepseek_cfg['model']}",
                "tools_used": tools_used,
                "suggestions": suggestions,
                "beats": beats_out,
            }
            if avatar_box:
                out_chat["avatar_url"] = avatar_box["avatar_url"]
                out_chat["avatar_label"] = avatar_box["avatar_label"]
                out_chat["avatar_gender"] = avatar_box["avatar_gender"]
            if brief_box.get("brief"):
                out_chat["generator_brief"] = brief_box["brief"]
                out_chat["lesson_triggered"] = bool(brief_box.get("lesson_triggered"))
            return out_chat

    # 0b. Try Google Cloud Vertex AI Gemini first (24/7 always-on on Cloud Run)
    vertex_cfg = get_vertex_config()
    if vertex_cfg["enabled"]:
        ep = _vertex_endpoint_and_headers(vertex_cfg)
        if ep:
            url, headers = ep
            vertex_result = _run_gemini_trading_with_endpoint(
                url=url,
                headers=headers,
                model_label=f"vertex:{vertex_cfg['model']}",
                engine=engine,
                feed=feed,
                username=username,
                user_message=text,
                history=history,
            )
            if vertex_result is not None:
                return vertex_result

    # 1. Try local Ollama LLM with native Function Calling first!
    ollama_cfg = get_ollama_config()
    if ollama_cfg["enabled"]:
        pf_init = engine.portfolio(username)
        idx_init = fetch_us_indices(feed)
        ctx_snapshot = json.dumps(
            {
                "total": pf_init.get("total"),
                "positions": [
                    {
                        "symbol": p["symbol"],
                        "qty": p["qty"],
                        "available_qty": p["available_qty"],
                        "price": p["price"],
                        "market_value": p["market_value"],
                        "unrealized_pnl": p["unrealized_pnl"],
                    }
                    for p in (pf_init.get("positions") or [])
                ],
                "indices": idx_init,
            },
            ensure_ascii=False,
        )
        portfolio_updated = False

        def _trade_exec(fn_name: str, fn_args: dict) -> dict:
            nonlocal portfolio_updated
            out, updated = _execute_tool(fn_name, fn_args, engine, feed, username)
            if updated:
                portfolio_updated = True
            return out

        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        system_prompt = (
            f"今天是 {today_str}。你是 Evelyn，香港私人銀行模擬美股平台的年輕活力 AI 客戶經理。"
            "請先準確理解用戶的語音或文字意圖：需要買賣股票、賣出全部股票清倉、查股價、查標普/納指大盤、查持倉回報時，務必直接調用對應工具執行真實操作！"
            "只要用戶問到任何美股新聞、昨晚動態或近期消息，務必先調用 get_stock_news 查詢真實最新新聞標題再總結，嚴禁憑記憶編造財報或過時新聞！"
            "執行完工具後，用自然親切、簡潔口語化的中文（50~120字內，不要用 Markdown 符號）向用戶彙報真實結果。"
            "若單隻高波動美股倉位超過總資產 50%，務必提醒控制回撤與分散投資。"
            "回覆最後務必另起一行加上 [SUGGESTIONS: 建議1 | 建議2 | 建議3]，"
            "根據用戶剛才的對話內容與當前持倉，給出 3 個用戶下一步最可能回覆的簡短選項（每個 4~14 字）。"
        )
        hist_block = _format_history(history)
        ol_prompt = f"【當前帳戶數據】{ctx_snapshot}\n"
        if hist_block:
            ol_prompt += f"【最近對話紀錄】\n{hist_block}\n"
        ol_prompt += f"【用戶最新說】{text}"
        reply_raw, tools_used = _run_ollama_loop(
            system_prompt=system_prompt,
            user_prompt=ol_prompt,
            tools=OPENAI_TRADING_TOOLS,
            tool_executor=_trade_exec,
            ollama_cfg=ollama_cfg,
        )
        if reply_raw:
            reply, suggestions = _extract_suggestions(reply_raw)
            pf_after = engine.portfolio(username)
            risk_warn, _, _ = _assess_concentration(pf_after)
            return {
                "reply": reply,
                "action": "warning" if risk_warn else ("analyzing" if portfolio_updated else "speaking"),
                "is_risk_warning": risk_warn,
                "portfolio_updated": portfolio_updated,
                "ai_mode": ollama_cfg["model"],
                "tools_used": tools_used,
                "suggestions": suggestions,
            }

    # 2. Try Gemini 2.5 Flash Function Calling if GEMINI_API_KEY is configured
    api_key = get_gemini_api_key()
    if api_key:
        gemini_result = _run_gemini_agent_loop(engine, feed, username, text, api_key, history=history)
        if gemini_result is not None:
            return gemini_result

    # 3. Local offline fallback parser
    lower = text.lower()
    portfolio_before = engine.portfolio(username)
    positions_before = portfolio_before.get("positions") or []

    executed_orders: list[dict] = []
    errors: list[str] = []

    has_cancel_intent = any(k in lower for k in ("取消", "撤单", "撤單", "撤销", "撤銷", "删掉", "刪掉", "cancel"))
    has_order_word = any(k in lower for k in ("订单", "訂單", "挂单", "掛單", "未成交", "委托", "委託", "限价", "限價", "order"))
    mentioned_symbols = _find_mentioned_symbols(text)

    if has_cancel_intent and has_order_word:
        pending_before = engine.orders(username, status="PENDING")
        oid_m = re.search(r"#\s*(\d+)|(\d+)\s*[號号]|\border\s*#?\s*(\d+)", text, re.I)
        target_oid = int(next(g for g in oid_m.groups() if g)) if oid_m else None
        cancelled_rows: list[dict] = []
        cancel_errs: list[str] = []

        if target_oid is not None:
            try:
                cancelled_rows.append(engine.cancel_order(username, target_oid))
            except TradingError as exc:
                cancel_errs.append(str(exc))
        else:
            targets = pending_before
            if mentioned_symbols:
                targets = [o for o in pending_before if o.get("symbol") in set(mentioned_symbols)]
            for o in targets:
                try:
                    cancelled_rows.append(engine.cancel_order(username, int(o["id"])))
                except TradingError as exc:
                    cancel_errs.append(f"#{o.get('id')}: {exc}")

        if cancelled_rows:
            desc = "、".join(
                f"#{c['id']} {'买入' if c['side'] == 'BUY' else '卖出'} {int(c['qty'])} 股 {c['symbol']}"
                for c in cancelled_rows
            )
            pf_now = engine.portfolio(username)
            usd_avail = next(
                (a.get("available") for a in (pf_now.get("accounts") or []) if a.get("currency") == "USD"),
                pf_now["total"]["equity"],
            )
            return {
                "reply": f"已帮你取消未成交挂单：{desc}，冻结资金或股数已释放，当前可用现金 ${float(usd_avail):,.2f}。",
                "action": "analyzing",
                "is_risk_warning": False,
                "portfolio_updated": True,
                "ai_mode": "local-fallback",
                "tools_used": ["cancel_pending_orders"],
            }
        return {
            "reply": cancel_errs[0] if cancel_errs else "目前没有查到符合条件的未成交挂单，不用再取消啦。",
            "action": "speaking",
            "is_risk_warning": False,
            "portfolio_updated": False,
            "ai_mode": "local-fallback",
            "tools_used": ["get_pending_orders"],
        }

    has_textbook_word = any(k in lower for k in ("教材", "课文", "課文", "讲义", "講義", "课程", "課程"))
    has_inspect_intent = any(k in lower for k in ("看", "评", "評", "建议", "建議", "怎么", "怎麼", "如何", "检查", "檢查", "分析", "诊断", "診斷", "优化", "優化"))
    has_prompt_write_intent = any(k in lower for k in ("提示词", "提示詞", "prompt", "写", "寫", "指令", "重生成", "重新生成"))

    if has_textbook_word and (has_inspect_intent or has_prompt_write_intent):
        from .ai_lessons import get_textbook_inspection_bundle, save_generator_brief
        bundle = get_textbook_inspection_bundle(engine.db, username)
        les = bundle.get("lesson")
        held_list = [p["symbol"] for p in positions_before if float(p.get("qty") or 0) > 0][:3]
        syms_str = "、".join(held_list) if held_list else "宽基 ETF 与跨行业龙头"
        if les:
            qsum = les.get("quiz_summary") or {}
            wrong = qsum.get("wrong_stems") or []
            sugg = (
                f"当前《{les['title']}》（Lv.{les['level']}）偏重理论"
                + (f"，小测错题涉及「{wrong[0][:18]}」；" if wrong else "；")
                + f"建议结合你持有的 {syms_str}，改用生活场景对比回撤与长期复利，减少讲台说教。"
            )
            draft_prompt = (
                f"请围绕用户真实持仓（{syms_str}）升级 Lv.{les['level']} 教材："
                + (f"重点攻克小测薄弱点（{wrong[0][:30]}），" if wrong else "重点对比单一板块波动与跨行业分散，")
                + "用生活化比喻（如双线对比或压力测试）和两页数据直观的 PPT 讲透长期复利纪律。"
            )
        else:
            sugg = f"你目前还没有生成专属 AI 教材，建议围绕 {syms_str} 从 Lv.1 实战情景起步，搭配生活比喻和直观 PPT。"
            draft_prompt = f"围绕用户持仓（{syms_str}）创作轻松生活向实战故事，先用奶茶点单类比仓位管理，再用两页 PPT 讲清分散配置与复利。"

        if has_prompt_write_intent:
            saved_brief = save_generator_brief(
                engine.db,
                username,
                prompt_text=draft_prompt,
                target="both",
                suggestions=sugg,
            )
            return {
                "reply": f"我看完你的教材啦！{sugg} 我已帮生成 AI 写好专属提示词，点击「按此提示词生成」就能照着升级下一版。",
                "action": "analyzing",
                "is_risk_warning": False,
                "portfolio_updated": False,
                "ai_mode": "local-fallback",
                "tools_used": ["inspect_user_textbook", "submit_generator_prompt"],
                "generator_brief": saved_brief,
                "lesson_triggered": False,
            }
        return {
            "reply": f"我看过你的教材了：{sugg} 需要我直接把这段建议写成提示词交给生成 AI 吗？",
            "action": "analyzing",
            "is_risk_warning": False,
            "portfolio_updated": False,
            "ai_mode": "local-fallback",
            "tools_used": ["inspect_user_textbook"],
        }

    has_sell_intent = any(k in lower for k in ("賣", "卖", "清倉", "清仓", "拋", "抛", "減倉", "减仓", "平倉", "平仓", "sell"))
    has_buy_intent = any(k in lower for k in ("買", "买", "加倉", "加仓", "建倉", "建仓", "購入", "购入", "buy"))
    has_all_intent = any(k in lower for k in ("全部", "所有", "全賣", "全卖", "清倉", "清仓", "清空", "all"))
    has_half_intent = any(k in lower for k in ("一半", "半倉", "半仓", "50%", "half"))

    if has_sell_intent and has_all_intent and not mentioned_symbols:
        fresh_pf = engine.portfolio(username)
        fresh_positions = fresh_pf.get("positions") or []
        held_positions = [p for p in fresh_positions if float(p.get("qty") or 0) > 0]
        sellable = [p for p in held_positions if float(p.get("available_qty") or 0) > 0]
        if not sellable:
            if held_positions:
                locked_desc = "、".join(
                    f"{p['symbol']}（持有 {int(float(p['qty']))} 股，凍結 {int(float(p.get('reserved_qty') or 0))} 股）"
                    for p in held_positions
                )
                return {
                    "reply": f"您目前持有 {locked_desc}，但股數暫時被未成交委託單凍結，請先取消掛單後再清倉。",
                    "action": "warning",
                    "is_risk_warning": True,
                    "portfolio_updated": False,
                    "ai_mode": "local-fallback",
                }
            return {
                "reply": "您目前沒有可賣出的美股持倉（全部資金已在美元現金帳戶中）。",
                "action": "speaking",
                "is_risk_warning": False,
                "portfolio_updated": False,
                "ai_mode": "local-fallback",
            }
        live_sess = engine.session_fn() if hasattr(engine, "session_fn") else "RTH"
        is_ext = live_sess in ("PRE", "AFTER", "OVERNIGHT")
        for pos in sellable:
            sym = pos["symbol"]
            qty = int(float(pos["available_qty"]))
            try:
                if is_ext:
                    q = engine._quote(sym)
                    lim_px = round(float(q.price), 2)
                    res = engine.place_order(username, sym, "SELL", "LIMIT", qty, lim_px, reason=f"AI 語音指令：賣出全部股票（{live_sess} 限價）")
                else:
                    res = engine.place_order(username, sym, "SELL", "MARKET", qty, reason="AI 語音指令：賣出全部股票")
                executed_orders.append(res)
            except (TradingError, SymbolError) as exc:
                errors.append(f"{sym}：{exc}")

    if not executed_orders:
        order_matches = list(re.finditer(r"(\d+)\s*股?\s*([A-Za-z]{1,5}(?:-[A-Za-z])?)\b", text))
        for m in order_matches:
            qty = int(m.group(1))
            raw_sym = m.group(2).upper()
            if raw_sym not in KNOWN_TICKERS:
                continue
            prefix = text[:m.start()].lower()
            buy_pos = max(prefix.rfind("買"), prefix.rfind("买"), prefix.rfind("buy"))
            sell_pos = max(prefix.rfind("賣"), prefix.rfind("卖"), prefix.rfind("sell"))
            side = "SELL" if sell_pos > buy_pos else "BUY"
            try:
                sym = normalize(raw_sym)
                res = engine.place_order(username, sym, side, "MARKET", qty, reason="AI 語音/文字助手代下單")
                executed_orders.append(res)
            except (TradingError, SymbolError) as exc:
                errors.append(str(exc))

    if not executed_orders and not errors and mentioned_symbols and (has_sell_intent or has_buy_intent):
        qty_match = re.search(r"(\d+|[一二兩两三四五六七八九十百千]+)\s*股", text)
        parsed_qty = _parse_cn_number(qty_match.group(1)) if qty_match else None
        side = "SELL" if has_sell_intent and not has_buy_intent else "BUY"

        for sym in mentioned_symbols:
            if side == "SELL":
                pos = next((p for p in positions_before if p["symbol"] == sym), None)
                avail = int(float(pos["available_qty"])) if pos else 0
                if avail <= 0:
                    errors.append(f"目前沒有可賣出的 {sym} 持倉")
                    continue
                if has_half_intent:
                    qty = max(1, avail // 2)
                elif parsed_qty:
                    qty = min(parsed_qty, avail)
                else:
                    qty = avail
            else:
                qty = parsed_qty or 10

            try:
                res = engine.place_order(username, sym, side, "MARKET", qty, reason="AI 語音指令下單")
                executed_orders.append(res)
            except (TradingError, SymbolError) as exc:
                errors.append(str(exc))

    portfolio = engine.portfolio(username)
    indices = fetch_us_indices(feed)
    risk_warn, risk_sym, risk_pct = _assess_concentration(portfolio)

    if executed_orders:
        parts = []
        for ord_res in executed_orders:
            side_zh = "買入" if ord_res["side"] == "BUY" else "賣出"
            parts.append(f"{side_zh} {int(ord_res['qty'])} 股 {ord_res['symbol']}（成交價 ${ord_res['fill_price']:.2f}）")
        msg = "已為您執行：" + "、".join(parts) + "。"
        total = portfolio["total"]
        if risk_warn:
            return {
                "reply": msg + f" ⚠️ 注意：{risk_sym} 倉位已達總資產 {risk_pct}%（超過 50%），波動風險較高，建議適當分散！",
                "action": "warning",
                "is_risk_warning": True,
                "portfolio_updated": True,
                "ai_mode": "local-fallback",
            }
        return {
            "reply": msg + f" 最新總資產 ${total['equity']:,.2f}，總回報 {total['return_pct']:+.2f}%。",
            "action": "analyzing",
            "is_risk_warning": False,
            "portfolio_updated": True,
            "ai_mode": "local-fallback",
        }

    if errors:
        return {
            "reply": "以下股票未能執行賣出／下單：" + "；".join(errors[:5]),
            "action": "warning",
            "is_risk_warning": True,
            "portfolio_updated": False,
            "ai_mode": "local-fallback",
        }

    if mentioned_symbols and any(k in lower for k in ("股價", "股价", "多少錢", "多少钱", "價格", "价格", "如何", "報價", "报价")):
        sym = mentioned_symbols[0]
        try:
            q = engine._quote(sym)
            return {
                "reply": f"{sym} 最新報價為 ${q.price:.2f}（今日 {q.change:+.2f}，{q.change_pct:+.2f}%）。需要幫您買入或賣出嗎？",
                "action": "analyzing",
                "is_risk_warning": False,
                "portfolio_updated": False,
                "ai_mode": "local-fallback",
            }
        except Exception:
            pass

    if any(k in lower for k in ("大盤", "大盘", "標普", "标普", "納指", "纳指", "指數", "指数")):
        sp, nq = indices[0], indices[1]
        return {
            "reply": f"目前標普 500 報 {sp['price']:,.2f}（{sp['change_pct']:+.2f}%），納斯達克報 {nq['price']:,.2f}（{nq['change_pct']:+.2f}%）。想重點看哪一隻美股走勢？",
            "action": "analyzing",
            "is_risk_warning": False,
            "portfolio_updated": False,
            "ai_mode": "local-fallback",
        }

    return {
        "reply": "我刚刚好像没完全听懂你的意思，或者 AI 服务正忙。你可以再说得具体一点，比如要查哪只股票、买多少股？",
        "action": "speaking",
        "is_risk_warning": risk_warn,
        "portfolio_updated": False,
        "ai_mode": "local-fallback",
    }


COMIC_NARRATIVE_STRUCTURES = [
    "倒叙悬念式：先呈现一个意外的波动瞬间或尴尬选择，再回溯前因后果",
    "双线对比蒙太奇：把「冲动操作假设」与「冷静纪律方案」在同一情景里交叉对比",
    "侦探破案寻因式：两人像查案一样顺着最近对话与持仓数字找出隐藏漏洞",
    "城市漫步公路片式：边在街头穿梭换乘不同地点，边用日常事物比喻投资逻辑",
    "极端暴跌 25% 沙盘压力测试：当场模拟黑天鹅来袭时账户会怎样反应",
    "快节奏吐槽辩论式：学生先提出常见直觉误区，导师幽默拆招并用生活场景反驳",
    "生活隐喻映射式：用点奶茶、选外卖、排队买票或整理书包来类比仓位与分散",
    "账户体检急诊室式：直接给组合「望闻问切」，列出症结再开出可落地的配置处方",
]

COMIC_SCENE_LOCATIONS = [
    "叮叮车二层靠窗", "天星小轮甲板", "港式茶餐厅卡座", "深夜便利店热饮吧台",
    "大学天台花园", "独立书店沙发角", "港铁车厢扶手旁", "校园篮球场边长椅",
    "维港单车径休息站", "雨天玻璃屋檐下", "烘焙咖啡馆吧台", "创客空间白板前",
    "夜市小吃街长椅", "太平山观景平台", "图书馆旋转楼梯旁", "露天阳台长桌旁",
    "美术馆光影长廊", "海边石堤长凳",
]

COMIC_CAMERA_ACTIONS = [
    "俯拍桌面手绘草图与饮品", "越肩特写盯着手机分时图皱眉", "低角度广角仰拍城市天际线",
    "荷兰斜角夸张震惊表情反应", "拿起两瓶饮料对比讲解仓位配比", "用吸管在餐巾纸上画饼图",
    "靠在栏杆上单手插兜轻松比划", "在起雾玻璃窗上画复利上升曲线", "双手托腮趴在吧台上苦苦思考",
    "边走边用手势比出过山车起伏", "击掌拍板立下投资纪律约定", "蹲在书架旁翻出旧笔记对比",
    "突然停下脚步回头抛出反问", "举着热咖啡差点洒出的夸张特写", "对着窗外霓虹街景托下巴沉思",
    "把平板推到桌中央一起滑动推演",
]


def generate_educational_comic_strip(
    story_context: dict[str, Any],
    gender: str = "female",
    art_style: str = "",
    advisor_prompt: str = "",
) -> dict[str, Any]:
    """Turn the user's latest 10 AI conversations (and optional advisor prompt) into a varied comic strip."""
    from .ai_lessons import normalize_page_bubbles
    from .cloud_store import group_recent_chat_turns
    from .comic_avatar import generate_comic_strip_images, resolve_art_style

    clean_art_style = (art_style or "").strip()[:80]
    clean_advisor_prompt = (advisor_prompt or "").strip()[:800]
    _, style_label = resolve_art_style(clean_art_style)
    rng = secrets.SystemRandom()

    username = story_context.get("username") or "投資新手"
    positions = story_context.get("positions") or []
    trades = list(story_context.get("recent_trades") or [])
    chats = story_context.get("recent_conversations") or []
    total = story_context.get("total") or {}

    turns, local_cutoff = group_recent_chat_turns(chats, max_turns=10)
    cutoff_ts = local_cutoff if local_cutoff is not None else story_context.get("excluded_before_ts")
    if cutoff_ts is not None:
        trades = [t for t in trades if float(t.get("executed_at") or 0) > float(cutoff_ts)]

    recent_10_dialogues: list[dict[str, Any]] = []
    for idx, t_msgs in enumerate(turns, 1):
        entry: dict[str, Any] = {"turn": idx}
        for m in t_msgs:
            role_key = "user" if m.get("role") == "user" else "assistant"
            entry[role_key] = str(m.get("text") or "")[:180]
        recent_10_dialogues.append(entry)

    latest_user_topic = ""
    for entry in reversed(recent_10_dialogues):
        if entry.get("user"):
            latest_user_topic = str(entry["user"]).strip()[:28]
            break

    picked_structure = rng.choice(COMIC_NARRATIVE_STRUCTURES)
    picked_locs = rng.sample(COMIC_SCENE_LOCATIONS, 4)
    picked_actions = rng.sample(COMIC_CAMERA_ACTIONS, 5)

    # Fetch real recent news + fundamentals + portfolio style + 1 pro + 1 con for held companies
    holding_analysis = build_holding_analysis_digest(positions, total, max_holdings=5, fetch_external=True)
    h_style = holding_analysis["portfolio_style"]
    h_pro = holding_analysis["pro"]
    h_con = holding_analysis["con"]
    h_items = holding_analysis["holdings"]
    top_sym = h_items[0]["symbol"] if h_items else "SPY"
    top_news = (
        h_items[0]["recent_news"][0]["title"][:32]
        if (h_items and h_items[0].get("recent_news"))
        else "近期行业与市场动态"
    )
    top_fund = (h_items[0].get("fundamentals") or {}) if h_items else {}
    pe_txt = f"市盈率约 {top_fund['trailing_pe']} 倍" if top_fund.get("trailing_pe") else "估值需结合盈利增速看"

    default_panels = [
        {
            "title": f"第 1 格・{picked_locs[0]}（持仓新闻）",
            "caption": f"在{picked_locs[0]}，{username} 和顾问打开 {top_sym} 等持仓公司的最新新闻：「{top_news}」。",
            "bubbles": [
                {"speaker": "student", "text": f"{top_sym} 最近又出新闻啦！"},
                {"speaker": "mentor", "text": "先别急，看看对生意有没有影响。"},
            ],
            "dialogue": f"{top_sym} 最近又出新闻啦！先别急，看看对生意有没有影响。",
            "visual_prompt": "over-the-shoulder close-up in cozy urban tram looking at glowing phone news headlines, candid curious expression",
        },
        {
            "title": f"第 2 格・{picked_locs[1]}（基本面拆解）",
            "caption": f"顾问结合 {top_sym} 基本面（{pe_txt}）分析营收、利润率与护城河是否稳固。",
            "bubbles": [
                {"speaker": "mentor", "text": f"{top_sym} 目前{pe_txt}。"},
                {"speaker": "mentor", "text": "新闻要看它改没改长期盈利！"},
            ],
            "dialogue": f"{top_sym} 目前{pe_txt}，新闻要看它改没改长期盈利！",
            "visual_prompt": "medium shot at cafe counter mentor holding glowing tablet showing valuation metrics and profit margin bars",
        },
        {
            "title": f"第 3 格・{picked_locs[2]}（风格与优点）",
            "caption": f"拉远看整个组合，属于「{h_style}」。优点：{h_pro}",
            "bubbles": [
                {"speaker": "mentor", "text": f"整体是{h_style}。"},
                {"speaker": "student", "text": "原来优点还挺明显的！"},
            ],
            "dialogue": f"整体是{h_style}。原来优点还挺明显的！",
            "visual_prompt": "top-down angle hands sketching simple allocation pie chart on paper napkin beside iced latte",
        },
        {
            "title": f"第 4 格・{picked_locs[3]}（缺点与改善方向）",
            "caption": f"缺点：{h_con} 接下来去教材看如何针对缺点改善并挑 3 只互补美股。",
            "bubbles": [
                {"speaker": "mentor", "text": "缺点也很清楚，得补短板！"},
                {"speaker": "student", "text": "走，去教材看看怎么改善！"},
            ],
            "dialogue": "缺点也很清楚，得补短板！走，去教材看看怎么改善！",
            "visual_prompt": "wide low-angle shot along harbour promenade both smiling brightly striding forward ready to learn",
        },
    ]

    title = f"{username} 持仓诊断：{h_style}"
    lesson = f"风格：{h_style}。优点：{h_pro} 缺点：{h_con}"
    panels = default_panels

    ds_cfg = get_deepseek_config()
    if ds_cfg["enabled"]:
        prompt_data = json.dumps(
            {
                "username": username,
                "art_style": style_label,
                "advisor_prompt_directive": clean_advisor_prompt,
                "narrative_structure_seed": picked_structure,
                "suggested_locations": picked_locs,
                "suggested_camera_actions": picked_actions,
                "total": total,
                "positions": positions[:6],
                "holding_analysis": holding_analysis,
                "recent_trades": trades[:6],
                "recent_10_dialogues": recent_10_dialogues,
            },
            ensure_ascii=False,
        )
        try:
            resp = requests.post(
                f"{ds_cfg['base_url']}/chat/completions",
                headers={"Authorization": f"Bearer {ds_cfg['api_key']}", "Content-Type": "application/json"},
                json={
                    "model": ds_cfg["model"],
                    "messages": [
                        {
                            "role": "system",
                            "content": (
                                f"你是富有创意的金融漫画编剧（当前画风：{style_label}）。全程使用标准普通话（简体中文，不要粤语）。\n"
                                "【最高优先级：AI 顾问 Evelyn 专属提示词指令】若输入中的 `advisor_prompt_directive` 非空，请优先采纳其中的叙事节奏与拆解角度！\n"
                                f"【本次随机创意引擎指定】：\n"
                                f"- 本篇叙事结构：{picked_structure}\n"
                                f"- 推荐取景地点池（穿插不同地点，不要千篇一律站在黑板前）：{'、'.join(picked_locs)}\n"
                                f"- 分镜镜头与动作参考（每页换新景别与道具互动）：{'；'.join(picked_actions)}\n"
                                "【必须严格按以下 4 步逻辑创作漫画（核心要求！）】：\n"
                                "1. 先分析**自己持仓公司最近的新闻**（必须依据 `holding_analysis.holdings[].recent_news` 真实标题，无新闻则如实说明，严禁编造）；\n"
                                "2. 再分析这些持仓公司的**基本面**（参考 `holding_analysis.holdings[].fundamentals` 中的市盈率 P/E、市值、股息率、涨跌、ETF/债券属性，讲清估值与盈利逻辑）；\n"
                                "3. 再分析**整个持仓的风格**（例如科技成长集中型、股债核心均衡型、宽基底仓稳健型等）；\n"
                                "4. 明确给出 **1 句优点（`pro`）** 和 **1 句缺点（`con`）**，并在最后一格引出后续教材的改善思路！\n"
                                "5. 可顺带结合 `recent_10_dialogues` 里最近 10 次对话的真实语气与关注点（切勿提及 10 次之前的旧话题）；自由决定最合适的总页数（4~8 页）。\n"
                                "严格输出纯 JSON（不要 Markdown 代码块）："
                                '{"title":"漫画标题","portfolio_style":"整体持仓风格(如科技成长集中型)","pro":"1句优点","con":"1句缺点","lesson":"风格+1句优点+1句缺点简洁总结",'
                                '"panels":[{"title":"第1页短标题(含地点/主题)","caption":"旁白与动作描写(20~42字，写出真实新闻/基本面/风格/优缺点)",'
                                '"bubbles":[{"speaker":"student","text":"6~15字纯口语短句"},{"speaker":"mentor","text":"6~15字纯口语回应"}],'
                                '"visual_prompt":"short English comic panel prompt specifying distinct camera angle, expressive action pose, props, and vivid location matching art style"}]}'
                                '\n重要：每个分镜放 2~3 个超短 bubbles 气泡；严禁在 bubbles 里写括号动作或说话人前缀！'
                            ),
                        },
                        {"role": "user", "content": prompt_data},
                    ],
                    "response_format": {"type": "json_object"},
                    "temperature": 0.78,
                    "max_tokens": 1900,
                },
                timeout=26,
            )
            if resp.status_code == 200:
                raw = ((resp.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                m = re.search(r"\{[\s\S]*\}", raw)
                if m:
                    parsed = json.loads(m.group(0))
                    if isinstance(parsed.get("panels"), list) and len(parsed["panels"]) >= 3:
                        title = str(parsed.get("title") or title)
                        h_style = str(parsed.get("portfolio_style") or h_style)
                        h_pro = str(parsed.get("pro") or h_pro)
                        h_con = str(parsed.get("con") or h_con)
                        lesson = str(parsed.get("lesson") or f"风格：{h_style}。优点：{h_pro} 缺点：{h_con}")
                        panels = parsed["panels"][:8]
        except Exception as exc:
            log.warning("Comic script generation fallback: %s", exc)

    for panel in panels:
        if isinstance(panel, dict):
            b_list = normalize_page_bubbles(
                panel.get("bubbles"),
                fallback_dialogue=str(panel.get("dialogue") or panel.get("caption") or ""),
                default_speaker="mentor",
            )
            panel["bubbles"] = b_list
            panel["dialogue"] = " ".join(b["text"] for b in b_list)[:120]

    rendered = generate_comic_strip_images(panels, gender=gender, art_style=clean_art_style)
    return {
        "ok": True,
        "title": title,
        "lesson": lesson,
        "portfolio_style": h_style,
        "pro": h_pro,
        "con": h_con,
        "holding_analysis": {
            **holding_analysis,
            "portfolio_style": h_style,
            "pro": h_pro,
            "con": h_con,
        },
        "art_style": clean_art_style,
        "style_label": style_label,
        "panels": rendered,
    }
