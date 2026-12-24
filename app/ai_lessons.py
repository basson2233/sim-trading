"""AI-personalised 5-level curriculum, tailored MC quiz, and portfolio-based 3-pick-1 stock recommendations.

After each educational comic is generated, the LLM writes:
1. A fresh step-by-step lesson (Markdown, Standard Mandarin) based on the comic story + user's real portfolio/trades/chats.
2. A 5-question multiple-choice quiz tailored directly to that lesson and the user's real portfolio.
3. 3 personalised unheld US stock recommendations (3-pick-1 mission: pass quiz + buy >= 1 recommended stock -> 1% equity boost & next set of 3 picks).

Levels (progressive, beginner -> advanced):
  1 入门 · 认识股票与账户
  2 基础 · 仓位与分散配置
  3 进阶 · 基本面与估值
  4 中高阶 · 风险管理与组合优化
  5 高阶 · 策略体系与宏观视野
"""
from __future__ import annotations

import json
import logging
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timezone
from typing import Any

import requests

from .curriculum import BOOST_EQUITY_PCT, CURRENT_WEEK_ID, CurriculumError
from .symbols import SymbolError, normalize
from .universe import UNIVERSE

log = logging.getLogger("sim-trading")

MAX_LEVEL = 3
QUIZ_TOTAL = 3
QUIZ_PER_LEVEL = 1
QUIZ_PASS_SCORE = 1
MAX_BOOST_BUY_USD = 100_000.0
STOCK_RETURN_BOOST_PCT = 0.01

LEVELS = [
    {"level": 1, "name": "入门", "topic": "认识股票与仓位分散"},
    {"level": 2, "name": "进阶", "topic": "基本面估值与回撤风控"},
    {"level": 3, "name": "高阶", "topic": "长期组合配置与实战纪律"},
]

_LEVEL_LONG_TERM_CONCEPTS: dict[int, str] = {
    1: "时间复利、仓位控制与跨行业低相关性分散（核心宽基 ETF 底仓）",
    2: "企业护城河、自由现金流与回撤非对称数学（跌50%需涨100%回本）",
    3: "核心-卫星长期资产配置、定期再平衡纪律与穿越牛熊周期",
}

_UNIVERSE_MAP: dict[str, dict[str, Any]] = {u["symbol"]: u for u in UNIVERSE}

# Ordered curated candidates present in UNIVERSE (and FakeFeed test prices) for deterministic fallback
_FALLBACK_CANDIDATES: list[tuple[str, str, str, str]] = [
    ("SPY", "标普500 ETF", "宽基ETF", "跟踪美国500大龙头公司，适合做组合核心底仓，有效分散单只个股波动"),
    ("JNJ", "强生", "医疗保健", "现金流稳健的全球医疗消费龙头，与高波动科技股相关性较低"),
    ("JPM", "摩根大通", "金融银行", "美国大型银行龙头，有助于平衡科技持仓并分散行业周期风险"),
    ("PG", "宝洁", "必需消费", "日常消费品龙头，防御性强，适合降低组合整体回撤幅度"),
    ("XOM", "埃克森美孚", "能源资源", "传统能源龙头，对冲通胀与成长股风格集中风险"),
    ("MSFT", "微软", "云计算/AI", "企业软件与云业务护城河深厚，盈利能见度高的优质核心资产"),
    ("AAPL", "苹果", "消费科技", "现金流充沛且生态稳固，波动通常低于高弹性成长股"),
    ("NVDA", "英伟达", "半导体AI", "AI算力核心受益股，建议搭配宽基ETF小仓位参与"),
    ("TSLA", "特斯拉", "新能源车", "高弹性成长代表，适合在核心底仓稳固后适量配置"),
]

_generating: set[str] = set()
_gen_lock = threading.Lock()


def ensure_lesson_schema(db: Any) -> None:
    """Create or migrate ai_lessons, ai_comics, ai_image_blobs, and ai_recommendations tables safely."""
    db.execute(
        "CREATE TABLE IF NOT EXISTS ai_lessons ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL, level INTEGER NOT NULL, "
        "title TEXT NOT NULL, markdown TEXT NOT NULL, comic_title TEXT, created_at TEXT NOT NULL, "
        "quiz_json TEXT, quiz_attempt_json TEXT, pages_json TEXT, director_note TEXT, hints_json TEXT, art_style TEXT, comic_prompt TEXT)"
    )
    cols = {r[1] for r in db.execute("PRAGMA table_info(ai_lessons)").fetchall()}
    if "quiz_json" not in cols:
        db.execute("ALTER TABLE ai_lessons ADD COLUMN quiz_json TEXT")
    if "quiz_attempt_json" not in cols:
        db.execute("ALTER TABLE ai_lessons ADD COLUMN quiz_attempt_json TEXT")
    if "pages_json" not in cols:
        db.execute("ALTER TABLE ai_lessons ADD COLUMN pages_json TEXT")
    if "director_note" not in cols:
        db.execute("ALTER TABLE ai_lessons ADD COLUMN director_note TEXT")
    if "hints_json" not in cols:
        db.execute("ALTER TABLE ai_lessons ADD COLUMN hints_json TEXT")
    if "art_style" not in cols:
        db.execute("ALTER TABLE ai_lessons ADD COLUMN art_style TEXT")
    if "comic_prompt" not in cols:
        db.execute("ALTER TABLE ai_lessons ADD COLUMN comic_prompt TEXT")
    db.execute("CREATE INDEX IF NOT EXISTS idx_ai_lessons_user ON ai_lessons(username, id)")

    db.execute(
        "CREATE TABLE IF NOT EXISTS ai_comics ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL, title TEXT NOT NULL, "
        "lesson_tip TEXT, panels_json TEXT NOT NULL, created_at TEXT NOT NULL, art_style TEXT)"
    )
    comic_cols = {r[1] for r in db.execute("PRAGMA table_info(ai_comics)").fetchall()}
    if "art_style" not in comic_cols:
        db.execute("ALTER TABLE ai_comics ADD COLUMN art_style TEXT")
    db.execute("CREATE INDEX IF NOT EXISTS idx_ai_comics_user ON ai_comics(username, id)")

    db.execute(
        "CREATE TABLE IF NOT EXISTS ai_image_blobs ("
        "token TEXT PRIMARY KEY, data BLOB NOT NULL, ctype TEXT NOT NULL, created_epoch REAL NOT NULL)"
    )

    db.execute(
        "CREATE TABLE IF NOT EXISTS ai_recommendations ("
        "username TEXT PRIMARY KEY, lesson_id INTEGER, level INTEGER NOT NULL DEFAULT 1, "
        "recs_json TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )

    db.execute(
        "CREATE TABLE IF NOT EXISTS ai_generator_briefs ("
        "username TEXT PRIMARY KEY, target TEXT NOT NULL DEFAULT 'both', "
        "prompt_text TEXT NOT NULL DEFAULT '', art_style TEXT DEFAULT '', "
        "suggestions TEXT DEFAULT '', updated_at TEXT NOT NULL)"
    )

    db.execute(
        "CREATE TABLE IF NOT EXISTS ai_user_progress ("
        "username TEXT PRIMARY KEY, current_level INTEGER NOT NULL DEFAULT 1, "
        "lv1_passed INTEGER NOT NULL DEFAULT 0, lv2_passed INTEGER NOT NULL DEFAULT 0, "
        "lv3_passed INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL)"
    )


def get_user_progress(db: Any, username: str) -> dict[str, Any]:
    """Return answer-gated Lv.1..Lv.3 progression for `username` (only advances when quiz is answered right)."""
    ensure_lesson_schema(db)
    row = db.execute(
        "SELECT current_level, lv1_passed, lv2_passed, lv3_passed FROM ai_user_progress WHERE username = ?",
        (username,),
    ).fetchone()
    if not row:
        now = datetime.now(timezone.utc).isoformat()
        db.execute(
            "INSERT OR IGNORE INTO ai_user_progress(username, current_level, lv1_passed, lv2_passed, lv3_passed, updated_at) "
            "VALUES (?,1,0,0,0,?)",
            (username, now),
        )
        return {
            "current_level": 1,
            "lv1_passed": False,
            "lv2_passed": False,
            "lv3_passed": False,
        }
    return {
        "current_level": max(1, min(MAX_LEVEL, int(row[0] or 1))),
        "lv1_passed": bool(row[1]),
        "lv2_passed": bool(row[2]),
        "lv3_passed": bool(row[3]),
    }


def _set_user_progress(
    db: Any,
    username: str,
    *,
    current_level: int,
    lv1_passed: bool,
    lv2_passed: bool,
    lv3_passed: bool,
) -> dict[str, Any]:
    ensure_lesson_schema(db)
    cur_lv = max(1, min(MAX_LEVEL, int(current_level or 1)))
    now = datetime.now(timezone.utc).isoformat()
    db.execute(
        "INSERT OR REPLACE INTO ai_user_progress(username, current_level, lv1_passed, lv2_passed, lv3_passed, updated_at) "
        "VALUES (?,?,?,?,?,?)",
        (username, cur_lv, 1 if lv1_passed else 0, 1 if lv2_passed else 0, 1 if lv3_passed else 0, now),
    )
    return {
        "current_level": cur_lv,
        "lv1_passed": bool(lv1_passed),
        "lv2_passed": bool(lv2_passed),
        "lv3_passed": bool(lv3_passed),
    }


def get_generator_brief(db: Any, username: str) -> dict[str, Any] | None:
    """Return the active advisor-written prompt brief for the Generator AI, if any."""
    ensure_lesson_schema(db)
    row = db.execute(
        "SELECT target, prompt_text, art_style, suggestions, updated_at FROM ai_generator_briefs WHERE username = ?",
        (username,),
    ).fetchone()
    if not row:
        return None
    target, prompt_text, art_style, suggestions, updated_at = row[0], row[1] or "", row[2] or "", row[3] or "", row[4] or ""
    if not (prompt_text or art_style or suggestions):
        return None
    return {
        "target": target if target in ("lesson", "comic", "both") else "both",
        "prompt_text": prompt_text,
        "art_style": art_style,
        "suggestions": suggestions,
        "updated_at": updated_at,
    }


def save_generator_brief(
    db: Any,
    username: str,
    *,
    prompt_text: str = "",
    target: str = "both",
    art_style: str = "",
    suggestions: str = "",
) -> dict[str, Any] | None:
    """Persist (or clear when empty) the AI advisor's prompt directive & suggestions for the Generator AI."""
    ensure_lesson_schema(db)
    clean_target = (target or "both").strip().lower()
    if clean_target not in ("lesson", "comic", "both"):
        clean_target = "both"
    clean_prompt = (prompt_text or "").strip()[:800]
    clean_style = (art_style or "").strip()[:80]
    clean_sugg = (suggestions or "").strip()[:400]
    if not (clean_prompt or clean_style or clean_sugg):
        db.execute("DELETE FROM ai_generator_briefs WHERE username = ?", (username,))
        return None
    now = datetime.now(timezone.utc).isoformat()
    db.execute(
        "INSERT OR REPLACE INTO ai_generator_briefs(username, target, prompt_text, art_style, suggestions, updated_at) "
        "VALUES (?,?,?,?,?,?)",
        (username, clean_target, clean_prompt, clean_style, clean_sugg, now),
    )
    return {
        "target": clean_target,
        "prompt_text": clean_prompt,
        "art_style": clean_style,
        "suggestions": clean_sugg,
        "updated_at": now,
    }


def get_textbook_inspection_bundle(db: Any, username: str) -> dict[str, Any]:
    """Return a concise structured snapshot of the user's current AI textbook, latest comic, quiz results, and generator brief."""
    ensure_lesson_schema(db)
    lesson = get_latest_lesson(db, username)
    lesson_view: dict[str, Any] | None = None
    if lesson:
        pages_view = []
        for pg in lesson.get("pages") or []:
            if not isinstance(pg, dict):
                continue
            item: dict[str, Any] = {
                "page": pg.get("page"),
                "mode": pg.get("mode"),
                "location": pg.get("location") or "",
                "title": pg.get("title") or "",
                "dialogue": pg.get("dialogue") or "",
                "key_point": pg.get("key_point") or "",
            }
            if isinstance(pg.get("ppt_slide"), dict):
                item["ppt_slide_title"] = pg["ppt_slide"].get("slide_title") or ""
                item["ppt_bullets"] = pg["ppt_slide"].get("bullets") or []
            pages_view.append(item)

        quiz = lesson.get("quiz") or {}
        q_map = {str(q.get("id")): q.get("stem", "") for q in (quiz.get("questions") or []) if isinstance(q, dict)}
        att = quiz.get("attempt") if isinstance(quiz.get("attempt"), dict) else None
        wrong_stems: list[str] = []
        if att and isinstance(att.get("details"), list):
            for d in att["details"]:
                if isinstance(d, dict) and not d.get("correct"):
                    stem = q_map.get(str(d.get("id") or ""))
                    if stem:
                        wrong_stems.append(stem[:80])

        lesson_view = {
            "id": lesson.get("id"),
            "level": lesson.get("level"),
            "level_name": lesson.get("level_name"),
            "level_topic": lesson.get("level_topic"),
            "title": lesson.get("title"),
            "comic_title": lesson.get("comic_title") or "",
            "art_style": lesson.get("art_style") or "",
            "director_note": lesson.get("director_note") or "",
            "comic_prompt": lesson.get("comic_prompt") or "",
            "created_at": lesson.get("created_at") or "",
            "pages": pages_view,
            "quiz_summary": {
                "total": quiz.get("total") or len(q_map),
                "attempted": bool(att),
                "score": att.get("score") if att else None,
                "passed": bool(att.get("passed")) if att else False,
                "wrong_stems": wrong_stems,
            },
        }

    comic_row = db.execute(
        "SELECT id, title, lesson_tip, panels_json, created_at, art_style FROM ai_comics "
        "WHERE username = ? ORDER BY id DESC LIMIT 1",
        (username,),
    ).fetchone()
    latest_comic: dict[str, Any] | None = None
    if comic_row:
        try:
            c_panels = json.loads(comic_row[3] or "[]")
        except Exception:  # noqa: BLE001
            c_panels = []
        latest_comic = {
            "id": comic_row[0],
            "title": comic_row[1] or "",
            "lesson": comic_row[2] or "",
            "art_style": comic_row[5] or "",
            "page_count": len(c_panels),
            "panel_titles": [str(p.get("title") or "") for p in c_panels[:8] if isinstance(p, dict)],
            "created_at": comic_row[4] or "",
        }

    return {
        "ok": True,
        "has_lesson": bool(lesson_view),
        "lesson": lesson_view,
        "latest_comic": latest_comic,
        "active_generator_brief": get_generator_brief(db, username),
    }


def persist_avatar_token(db: Any, image_url: str, max_blobs: int = 120) -> None:
    """Persist cached generated manga image bytes to SQLite so historical pages remain viewable."""
    url = str(image_url or "").strip()
    prefix = "/api/ai/avatar-image/"
    if not url.startswith(prefix):
        return
    token = url[len(prefix):].split("?")[0].strip()
    if not token:
        return
    from .comic_avatar import get_cached_avatar

    item = get_cached_avatar(token)
    if not item:
        return
    data, ctype = item
    ensure_lesson_schema(db)
    db.execute(
        "INSERT OR REPLACE INTO ai_image_blobs(token, data, ctype, created_epoch) VALUES (?,?,?,?)",
        (token, sqlite3.Binary(data), ctype, time.time()),
    )
    db.execute(
        "DELETE FROM ai_image_blobs WHERE token NOT IN "
        "(SELECT token FROM ai_image_blobs ORDER BY created_epoch DESC LIMIT ?)",
        (int(max_blobs),),
    )


def load_persisted_avatar_token(db: Any, token: str) -> tuple[bytes, str] | None:
    """Load persisted manga image bytes from SQLite and warm in-memory cache."""
    if not token:
        return None
    ensure_lesson_schema(db)
    row = db.execute("SELECT data, ctype FROM ai_image_blobs WHERE token = ?", (token,)).fetchone()
    if not row:
        return None
    data, ctype = bytes(row[0]), str(row[1])
    from .comic_avatar import _cache_put

    _cache_put(token, data, ctype, "persisted")
    return data, ctype


def _held_symbols(positions: list[dict[str, Any]] | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for p in positions or []:
        if float(p.get("qty") or 0) <= 0:
            continue
        sym = str(p.get("symbol") or "").strip().upper()
        if sym and sym not in seen:
            seen.add(sym)
            out.append(sym)
    return out


def _qty_map(positions: list[dict[str, Any]] | None) -> dict[str, int]:
    out: dict[str, int] = {}
    for p in positions or []:
        sym = str(p.get("symbol") or "").strip().upper()
        q = int(float(p.get("qty") or 0))
        if sym and q > 0:
            out[sym] = out.get(sym, 0) + q
    return out


def _fallback_recommendations(positions: list[dict[str, Any]] | None) -> tuple[str, list[dict[str, Any]]]:
    held = _held_symbols(positions)
    held_set = set(held)
    if held:
        held_str = "、".join(held[:4]) + (" 等" if len(held) > 4 else "")
        summary = f"你当前持有 {held_str}，建议优先补充不同赛道或宽基 ETF，降低单一板块回撤风险。"
    else:
        summary = "你目前还没有美股持仓，建议先从宽基 ETF 和不同行业龙头里选 1 只作为稳健起步底仓。"

    pool = [c for c in _FALLBACK_CANDIDATES if c[0] not in held_set]
    if len(pool) < 3:
        used = {c[0] for c in pool}
        pool.extend([c for c in _FALLBACK_CANDIDATES if c[0] not in used])

    items: list[dict[str, Any]] = []
    for sym, name, sector, base_reason in pool[:3]:
        if held:
            reason = f"补足你「{held[0]}」之外的{sector}配置：{base_reason}"
        else:
            reason = base_reason
        items.append({
            "symbol": sym,
            "name": name,
            "sector": sector,
            "reason": reason[:90],
        })
    return summary, items


def _normalize_recommendations(raw_recs: Any, positions: list[dict[str, Any]] | None, raw_summary: str = "") -> tuple[str, list[dict[str, Any]]]:
    fb_summary, fb_items = _fallback_recommendations(positions)
    held_set = set(_held_symbols(positions))
    summary = str(raw_summary or "").strip()[:140] or fb_summary

    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    if isinstance(raw_recs, list):
        for entry in raw_recs:
            if not isinstance(entry, dict):
                continue
            try:
                sym = normalize(str(entry.get("symbol") or ""))
            except SymbolError:
                continue
            if sym in held_set or sym in seen or sym not in _UNIVERSE_MAP:
                continue
            seen.add(sym)
            uinfo = _UNIVERSE_MAP[sym]
            name = str(entry.get("name") or uinfo["name_zh"] or sym).strip()[:24]
            sector = str(entry.get("sector") or "美股精选").strip()[:16]
            reason = str(entry.get("reason") or "与当前持仓形成行业互补，有助于优化风险收益比").strip()[:90]
            items.append({"symbol": sym, "name": name, "sector": sector, "reason": reason})
            if len(items) >= 3:
                break

    for fb in fb_items:
        if len(items) >= 3:
            break
        if fb["symbol"] not in seen:
            seen.add(fb["symbol"])
            items.append(fb)

    if len(items) < 3:
        for sym, name, sector, reason in _FALLBACK_CANDIDATES:
            if len(items) >= 3:
                break
            if sym not in seen:
                seen.add(sym)
                items.append({"symbol": sym, "name": name, "sector": sector, "reason": reason[:90]})

    return summary, items[:3]


def _fallback_quiz(level: int, comic: dict[str, Any] | None, story: dict[str, Any] | None) -> list[dict[str, Any]]:
    story = story or {}
    comic = comic or {}
    held = _held_symbols(story.get("positions"))
    main_sym = held[0] if held else "AAPL"
    lv = max(1, min(MAX_LEVEL, int(level)))
    info = LEVELS[lv - 1]
    comic_tip = str(comic.get("lesson") or "").strip() or f"围绕本级「{info['topic']}」，注重仓位控制与跨行业分散"

    raw = [
        {
            "level": 1,
            "stem": f"【Lv.1 入门】结合教材中「{comic_tip[:30]}」，初学美股配置时以下哪项做法最合理？",
            "choices": [
                {"key": "A", "text": "把全部资金压在涨得最快的一只热门股票上"},
                {"key": "B", "text": "控制单只个股仓位并跨行业或搭配宽基 ETF 分散配置"},
                {"key": "C", "text": "完全不看持仓占比，涨跌全凭心情追买"},
                {"key": "D", "text": "只要股票名字不同，哪怕全在同一行业也算充分分散"},
            ],
            "answer": "B",
            "explain": "Lv.1 入门要点：真正的分散配置需要跨行业或以宽基 ETF 做底仓，单一赛道的股票容易同涨同跌。",
        },
        {
            "level": 2,
            "stem": f"【Lv.2 进阶】若组合中重仓 {main_sym} 且遇到突发利空导致深度回调，关于仓位上限与回撤控制哪项正确？",
            "choices": [
                {"key": "A", "text": "80%～100% 满仓单票才能尽快暴富"},
                {"key": "B", "text": "单只个股控制在总资产 15%～30% 以内，避免 -50% 需 +100% 才回本的重创"},
                {"key": "C", "text": "只要亏损就不断加倍融资摊平成本"},
                {"key": "D", "text": "回撤 50% 之后只需再涨 50% 就能回本"},
            ],
            "answer": "B",
            "explain": "Lv.2 进阶要点：亏 50% 需要后续涨 100% 才能回本，因此必须限制单票风险暴露并留足缓冲。",
        },
        {
            "level": 3,
            "stem": "【Lv.3 高阶】建立长期「核心-卫星」美股组合时，为什么建议先用 SPY/QQQ 等宽基 ETF 搭配低相关性龙头并写下买入理由？",
            "choices": [
                {"key": "A", "text": "因为宽基 ETF 保证每天上涨、永远不会下跌"},
                {"key": "B", "text": "因为核心宽基底仓能分散非系统性风险，明确长期纪律能避免盘中情绪化追高杀跌"},
                {"key": "C", "text": "因为买入后就再也不需要定期再平衡与复盘"},
                {"key": "D", "text": "因为所有行业在同一经济周期永远同涨同跌"},
            ],
            "answer": "B",
            "explain": "Lv.3 高阶要点：以宽基 ETF 与跨行业稳健龙头作为长期核心底仓，配合纪律化再平衡，方能稳健穿越牛熊周期。",
        },
    ]
    return [
        {
            "id": f"ai_q{idx + 1}",
            "level": int(item.get("level") or (idx + 1)),
            "stem": item["stem"],
            "choices": item["choices"],
            "answer": item["answer"],
            "explain": item["explain"],
        }
        for idx, item in enumerate(raw[:QUIZ_TOTAL])
    ]


def _normalize_quiz(raw_questions: Any, level: int, comic: dict[str, Any] | None, story: dict[str, Any] | None) -> list[dict[str, Any]]:
    fallback = _fallback_quiz(level, comic, story)
    cleaned: list[dict[str, Any]] = []
    seen_stems: set[str] = set()

    if isinstance(raw_questions, list):
        for q in raw_questions:
            if not isinstance(q, dict):
                continue
            stem = str(q.get("stem") or "").strip()
            ans = str(q.get("answer") or "").strip().upper()
            explain = str(q.get("explain") or "").strip() or "请回顾本课教材要点与分散配置原则。"
            raw_choices = q.get("choices") or []
            if not stem or stem in seen_stems or ans not in ("A", "B", "C", "D"):
                continue
            choice_map: dict[str, str] = {}
            for ch in raw_choices:
                if not isinstance(ch, dict):
                    continue
                k = str(ch.get("key") or "").strip().upper()
                txt = str(ch.get("text") or "").strip()
                if k in ("A", "B", "C", "D") and txt:
                    choice_map[k] = txt
            if len(choice_map) != 4:
                continue
            seen_stems.add(stem)
            cleaned.append({
                "stem": stem[:240],
                "choices": [{"key": k, "text": choice_map[k][:140]} for k in ("A", "B", "C", "D")],
                "answer": ans,
                "explain": explain[:200],
            })
            if len(cleaned) >= QUIZ_TOTAL:
                break

    for fb in fallback:
        if len(cleaned) >= QUIZ_TOTAL:
            break
        if fb["stem"] not in seen_stems:
            seen_stems.add(fb["stem"])
            cleaned.append({
                "stem": fb["stem"],
                "choices": fb["choices"],
                "answer": fb["answer"],
                "explain": fb["explain"],
            })

    return [
        {
            "id": f"ai_q{idx + 1}",
            "level": min(MAX_LEVEL, idx + 1),
            "stem": q["stem"],
            "choices": q["choices"],
            "answer": q["answer"],
            "explain": q["explain"],
        }
        for idx, q in enumerate(cleaned[:QUIZ_TOTAL])
    ]


def public_ai_quiz(
    quiz_list: list[dict[str, Any]],
    attempt: dict[str, Any] | None,
    lesson_id: int,
    progress: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Strip answer keys & explanations before sending AI quiz to clients."""
    prog = progress or {"current_level": 1, "lv1_passed": False, "lv2_passed": False, "lv3_passed": False}
    cur_lv = max(1, min(MAX_LEVEL, int(prog.get("current_level") or 1)))
    return {
        "lesson_id": lesson_id,
        "total": len(quiz_list),
        "perLevel": QUIZ_PER_LEVEL,
        "passScore": QUIZ_PASS_SCORE,
        "current_level": cur_lv,
        "level_passed": {
            "1": bool(prog.get("lv1_passed")),
            "2": bool(prog.get("lv2_passed")),
            "3": bool(prog.get("lv3_passed")),
        },
        "lv3_passed": bool(prog.get("lv3_passed")),
        "questions": [
            {
                "id": q["id"],
                "level": min(MAX_LEVEL, int(q.get("level") or (idx + 1))),
                "level_name": LEVELS[min(MAX_LEVEL, int(q.get("level") or (idx + 1))) - 1]["name"],
                "stem": q["stem"],
                "choices": q["choices"],
            }
            for idx, q in enumerate(quiz_list)
        ],
        "attempt": attempt,
    }


_CN_STEPS = ("第一步", "第二步", "第三步", "第四步", "第五步", "第六步")


_SPEAKER_PREFIX_RE = re.compile(
    r"^\s*(?:主角|学生|大学生|同学|小陈|我|导师|老师|学姐|理财师|客户经理|旁白|Evelyn)\s*"
    r"(?:[（(][^）)]*[）)])?\s*[：:]\s*",
    re.IGNORECASE,
)
_PAREN_NOTE_RE = re.compile(r"[（(]([^）)]{1,80})[）)]")
_BRACKET_NOTE_RE = re.compile(r"[【\[][^】\]]{1,50}[】\]]")
_TICKER_OR_NUM_RE = re.compile(r"^[A-Z0-9.%+\-\s]{1,12}$")


def clean_location_label(raw: str) -> str:
    """Strip parenthetical camera/prop notes from scene locations and cap cleanly."""
    s = str(raw or "").strip()
    s = _PAREN_NOTE_RE.sub("", s)
    s = _BRACKET_NOTE_RE.sub("", s)
    s = re.sub(r"\s{2,}", " ", s).strip(" ··,，、：:-—")
    return s[:16]


def clean_spoken_bubble_text(raw: str) -> str:
    """Strip speaker labels and screenplay stage directions, leaving only natural spoken words."""
    s = str(raw or "").strip()
    s = _SPEAKER_PREFIX_RE.sub("", s)

    def _keep_or_drop(m: re.Match[str]) -> str:
        inner = m.group(1).strip()
        return m.group(0) if _TICKER_OR_NUM_RE.fullmatch(inner) else ""

    s = _PAREN_NOTE_RE.sub(_keep_or_drop, s)
    s = _BRACKET_NOTE_RE.sub("", s)
    s = s.strip().strip("「」“”\"' ")
    s = re.sub(r"\s{2,}", " ", s).strip()
    return s


def _split_short_clauses(text: str, max_len: int = 22) -> list[str]:
    clean = clean_spoken_bubble_text(text)
    if not clean:
        return []
    if len(clean) <= max_len:
        return [clean]
    parts = [p.strip() for p in re.split(r"(?<=[。！？!?；;…])\s*", clean) if p.strip()]
    out: list[str] = []
    for part in parts:
        if len(part) <= max_len:
            out.append(part)
            continue
        sub = [x.strip() for x in re.split(r"(?<=[，,——])\s*", part) if x.strip()]
        buf = ""
        for piece in sub:
            if not buf:
                buf = piece
            elif len(buf) + len(piece) <= max_len:
                buf += piece
            else:
                out.append(buf.rstrip("，,"))
                buf = piece
        if buf:
            out.append(buf.rstrip("，,"))
    final: list[str] = []
    for chunk in out:
        while len(chunk) > max_len:
            final.append(chunk[:max_len])
            chunk = chunk[max_len:].strip()
        if chunk:
            final.append(chunk)
    return final[:3]


def normalize_page_bubbles(
    raw_bubbles: Any,
    fallback_dialogue: str = "",
    default_speaker: str = "mentor",
) -> list[dict[str, str]]:
    """Produce 1-3 short, stage-direction-free spoken bubbles for a comic/textbook panel."""
    out: list[dict[str, str]] = []
    if isinstance(raw_bubbles, list):
        for item in raw_bubbles:
            if isinstance(item, dict):
                sp = str(item.get("speaker") or default_speaker).strip().lower()
                sp = "student" if sp in ("student", "user", "主角", "学生") else "mentor"
                txt = str(item.get("text") or item.get("line") or item.get("dialogue") or "")
            else:
                sp = default_speaker
                txt = str(item or "")
            for chunk in _split_short_clauses(txt, max_len=22):
                out.append({"speaker": sp, "text": chunk})
                if len(out) >= 3:
                    break
            if len(out) >= 3:
                break

    if not out and fallback_dialogue:
        for chunk in _split_short_clauses(fallback_dialogue, max_len=22):
            out.append({"speaker": default_speaker, "text": chunk})
            if len(out) >= 3:
                break
    return out[:3]


def _normalize_ppt_slide(raw_slide: Any, fallback_slide: dict[str, Any] | None = None, title: str = "", bullets_fallback: list[str] | None = None) -> dict[str, Any]:
    fb = fallback_slide or {}
    if not isinstance(raw_slide, dict):
        raw_slide = {}
    deck_tag = str(raw_slide.get("deck_tag") or fb.get("deck_tag") or "长期投资核心课件").strip()[:28]
    slide_title = str(raw_slide.get("slide_title") or fb.get("slide_title") or title or "长期投资原理").strip()[:48]

    bullets: list[str] = []
    raw_bullets = raw_slide.get("bullets") if isinstance(raw_slide.get("bullets"), list) else (fb.get("bullets") or bullets_fallback or [])
    for b in raw_bullets[:4]:
        txt = str(b or "").strip()
        if txt:
            bullets.append(txt[:90])
    if len(bullets) < 2 and fb.get("bullets"):
        for b in fb["bullets"]:
            if b not in bullets and len(bullets) < 3:
                bullets.append(b)

    out: dict[str, Any] = {
        "deck_tag": deck_tag,
        "slide_title": slide_title,
        "bullets": bullets,
    }
    for mkey in ("metric_left", "metric_right"):
        mval = raw_slide.get(mkey) if isinstance(raw_slide.get(mkey), dict) else fb.get(mkey)
        if isinstance(mval, dict) and (mval.get("label") or mval.get("value")):
            out[mkey] = {
                "label": str(mval.get("label") or "").strip()[:24],
                "value": str(mval.get("value") or "").strip()[:28],
            }
    return out


def _fallback_lesson_pages(level: int, comic: dict[str, Any] | None, story: dict[str, Any] | None) -> list[dict[str, Any]]:
    story = story or {}
    comic = comic or {}
    lv = max(1, min(MAX_LEVEL, int(level)))
    info = LEVELS[lv - 1]
    lt_concept = _LEVEL_LONG_TERM_CONCEPTS.get(lv, "长期分散与复利")
    positions = story.get("positions") or []
    held_list = _held_symbols(positions)
    syms = "、".join(held_list[:5]) or "暂未持仓"
    main_sym = held_list[0] if held_list else "科技热门股"
    comic_title = str(comic.get("title") or "投资实战课堂").strip()
    comic_tip = str(comic.get("lesson") or "").strip() or "避免追涨杀跌，建立可持有一年以上的理性组合"
    equity = (story.get("total") or {}).get("equity")
    eq_txt = f"{float(equity):,.0f}" if equity is not None else "1,000,000"
    from .ai_agent import build_holding_analysis_digest
    ha = comic.get("holding_analysis") if isinstance(comic.get("holding_analysis"), dict) else build_holding_analysis_digest(positions, story.get("total") or {}, max_holdings=5, fetch_external=False)
    h_style = str(ha.get("portfolio_style") or "多元混合型")
    h_pro = str(ha.get("pro") or "持仓分散度尚可，流动性充足。")
    h_con = str(ha.get("con") or "单一风格波动暴露仍需进一步平衡。")
    top_news = ""
    if ha.get("holdings") and ha["holdings"][0].get("recent_news"):
        top_news = str(ha["holdings"][0]["recent_news"][0].get("title") or "")[:36]
    news_line = f"「{top_news}」" if top_news else f"{main_sym} 等持仓公司的最新行业与财报动态"

    raw_pages = [
        {
            "mode": "story",
            "location": "港大宿舍・深夜",
            "title": "第一步：看清持仓公司最近新闻",
            "bubbles": [
                {"speaker": "student", "text": f"{main_sym} 最近有什么大新闻？"},
                {"speaker": "mentor", "text": "先看真实消息，别盲目恐慌！"},
            ],
            "dialogue": f"{main_sym} 最近有什么大新闻？先看真实消息，别盲目恐慌！",
            "caption": f"打开账户总净值 {eq_txt} 美元（持仓：{syms}），两人逐条核查 {news_line}。",
            "key_point": f"回顾：{comic_tip[:55]}",
            "visual_prompt": "late night Hong Kong university dorm desk bathed in warm desk lamp and soft blue laptop glow, student looking thoughtfully at real stock news headlines",
        },
        {
            "mode": "story",
            "location": "校园咖啡厅・午后",
            "title": "第二步：新闻怎么影响基本面",
            "bubbles": [
                {"speaker": "student", "text": "这些新闻会改变盈利吗？"},
                {"speaker": "mentor", "text": "关键看营收、利润率和护城河！"},
            ],
            "dialogue": "这些新闻会改变盈利吗？关键看营收、利润率和护城河！",
            "caption": f"午后咖啡厅里，导师结合 {main_sym} 的市盈率与现金流特点，拆解新闻究竟是短期情绪还是基本面拐点。",
            "key_point": "短期新闻常放大波动，真正决定长期股价的是企业盈利与现金流变化。",
            "visual_prompt": "sunlit Hong Kong university outdoor cafe table with iced coffee, young female financial mentor explaining company fundamentals on tablet",
        },
        {
            "mode": "ppt",
            "location": "导师研讨室",
            "title": "第三步：PPT 诊断——持仓风格与优缺点",
            "bubbles": [
                {"speaker": "mentor", "text": f"你整体属于{h_style}。"},
                {"speaker": "mentor", "text": "记住这 1 句优点和 1 句缺点！"},
            ],
            "dialogue": f"你整体属于{h_style}。记住这 1 句优点和 1 句缺点！",
            "caption": f"老师把账户结构投影成一页体检 PPT：先肯定核心优势，再直指最需要改善的短板。",
            "key_point": f"优点：{h_pro} 缺点：{h_con}",
            "visual_prompt": "young female financial mentor standing beside glowing portfolio style summary slide on seminar presentation screen",
            "ppt_slide": {
                "deck_tag": f"Lv.{lv} {info['name']}・持仓风格体检 PPT",
                "slide_title": f"整体持仓风格：{h_style}",
                "metric_left": {"label": "1 句优点", "value": h_pro[:28]},
                "metric_right": {"label": "1 句缺点", "value": h_con[:28]},
                "bullets": [
                    f"当前持仓概况：共 {len(held_list)} 只标的（{syms[:24]}）。",
                    f"优点：{h_pro}",
                    f"缺点：{h_con}",
                ],
            },
        },
        {
            "mode": "ppt",
            "location": "导师研讨室",
            "title": "第四步：PPT 改善方案——针对缺点补短板",
            "bubbles": [
                {"speaker": "mentor", "text": "知道缺点后，就要对症下药！"},
                {"speaker": "mentor", "text": "用低相关资产平滑回撤。"},
            ],
            "dialogue": "知道缺点后，就要对症下药！用低相关资产平滑回撤。",
            "caption": f"针对「{h_con[:26]}」，导师给出了具体的改善路线与再平衡纪律。",
            "key_point": "针对缺点补入宽基 ETF 或低相关性行业龙头，控制单票暴露。",
            "visual_prompt": "mentor standing next to presentation screen showing sector balance pie chart and smooth equity curve in bright university studio room",
            "ppt_slide": {
                "deck_tag": "对症改善・PPT 课件第 2 页",
                "slide_title": "如何针对当前缺点完成组合升级",
                "metric_left": {"label": "目前短板", "value": h_con[:28]},
                "metric_right": {"label": "改善方向", "value": "分散赛道 + 核心底仓"},
                "bullets": [
                    "先控制单一高波动资产比例，避免新闻利空引发净值同步大回撤。",
                    "把新增资金优先配给与现有持仓低相关的行业龙头或宽基/债券 ETF。",
                    "每次调仓前写下买入理由与基本面验证点，拒绝情绪化追涨杀跌。",
                ],
            },
        },
        {
            "mode": "story",
            "location": "维港黄昏步道",
            "title": "第五步：落地 3 只互补推荐股票",
            "bubbles": [
                {"speaker": "student", "text": "思路一下清晰多了！"},
                {"speaker": "student", "text": "这就去看推荐的 3 只股票！"},
            ],
            "dialogue": "思路一下清晰多了！这就去看推荐的 3 只股票！",
            "caption": "夕阳把海面染成金线，主角记录下改善计划。接下来到小测完成闯关，并在「推荐／加成」查看 3 只互补美股。",
            "key_point": "学练结合：答对 Lv.1→Lv.3 小测题目，并在「推荐／加成」买入推荐股（上限 $100,000）享 +1% 收益加成。",
            "visual_prompt": "golden hour sunset along Victoria Harbour promenade with towering glowing clouds, university student smiling peacefully holding smartphone beside financial mentor",
        },
    ]
    return [
        {
            "page": i + 1,
            "mode": p["mode"],
            "location": p["location"],
            "title": p["title"],
            "bubbles": p["bubbles"],
            "dialogue": p["dialogue"],
            "caption": p["caption"],
            "key_point": p["key_point"],
            "visual_prompt": p["visual_prompt"],
            **({"ppt_slide": p["ppt_slide"]} if p.get("ppt_slide") else {}),
            "image_url": "",
            "source": "pending",
        }
        for i, p in enumerate(raw_pages)
    ]


def _normalize_lesson_pages(raw_pages: Any, level: int, comic: dict[str, Any] | None, story: dict[str, Any] | None) -> list[dict[str, Any]]:
    fallback = _fallback_lesson_pages(level, comic, story)
    fb_ppt_pages = [p for p in fallback if p.get("mode") == "ppt"]
    cleaned: list[dict[str, Any]] = []
    if isinstance(raw_pages, list):
        for p in raw_pages[:6]:
            if not isinstance(p, dict):
                continue
            title = str(p.get("title") or "").strip()
            raw_dialogue = str(p.get("dialogue") or "").strip()
            caption = str(p.get("caption") or "").strip()
            key_point = str(p.get("key_point") or p.get("point") or "").strip()
            visual = str(p.get("visual_prompt") or "").strip()
            location = clean_location_label(str(p.get("location") or ""))
            if not (raw_dialogue or p.get("bubbles") or caption):
                continue
            raw_mode = str(p.get("mode") or "").strip().lower()
            is_ppt = raw_mode == "ppt" or isinstance(p.get("ppt_slide"), dict)
            mode = "ppt" if is_ppt else "story"

            step_prefix = _CN_STEPS[min(len(cleaned), len(_CN_STEPS) - 1)]
            if not title:
                title = f"{step_prefix}：{'PPT 长期投资精讲' if is_ppt else '真实情景推演'}"
            elif step_prefix not in title and not title.startswith("第"):
                title = f"{step_prefix}：{title}"

            bubbles = normalize_page_bubbles(
                p.get("bubbles"),
                fallback_dialogue=raw_dialogue or caption,
                default_speaker=("mentor" if is_ppt else "student"),
            )
            clean_dialogue = " ".join(b["text"] for b in bubbles)[:120]

            entry: dict[str, Any] = {
                "page": len(cleaned) + 1,
                "mode": mode,
                "location": (location or ("导师研讨室" if is_ppt else "校园日常"))[:16],
                "title": title[:44],
                "bubbles": bubbles,
                "dialogue": clean_dialogue,
                "caption": (caption or clean_dialogue)[:170],
                "key_point": (key_point or caption or clean_dialogue)[:95],
                "visual_prompt": (visual or f"Makoto Shinkai slice-of-life scene for {title}")[:240],
                "image_url": str(p.get("image_url") or ""),
                "source": str(p.get("source") or "pending"),
            }
            if is_ppt:
                fb_slide = fb_ppt_pages[0].get("ppt_slide") if fb_ppt_pages else None
                entry["ppt_slide"] = _normalize_ppt_slide(
                    p.get("ppt_slide"),
                    fallback_slide=fb_slide,
                    title=title,
                    bullets_fallback=[entry["caption"], entry["key_point"]],
                )
            cleaned.append(entry)

    if len(cleaned) < 3:
        return fallback

    # Ensure every textbook blends at least 1 PPT slide page alongside story scenes
    if not any(p.get("mode") == "ppt" for p in cleaned):
        target_idx = min(2, len(cleaned) - 1)
        tp = cleaned[target_idx]
        tp["mode"] = "ppt"
        tp["location"] = "理财导师研讨室·投影幕"
        fb_slide = fb_ppt_pages[0].get("ppt_slide") if fb_ppt_pages else None
        tp["ppt_slide"] = _normalize_ppt_slide(
            {},
            fallback_slide=fb_slide,
            title=tp["title"],
            bullets_fallback=[tp["caption"], tp["key_point"]],
        )
    return cleaned


def _pages_to_markdown(title: str, comic_title: str, pages: list[dict[str, Any]], director_note: str = "") -> str:
    lines = [f"# {title}", ""]
    if director_note:
        lines.append(f"> 🧠 **教学策划**：{director_note}")
        lines.append("")
    if comic_title:
        lines.append(f"> 本课根据你观看的漫画《{comic_title}》生成。")
        lines.append("")
    for p in pages:
        tag = "📊 PPT 课件" if p.get("mode") == "ppt" else f"🎬 {p.get('location') or '真实情景'}"
        lines.append(f"## {p['title']}（{tag}）")
        lines.append("")
        if p.get("dialogue"):
            lines.append(f"💬 **角色对话**：「{p['dialogue']}」")
            lines.append("")
        if p.get("caption"):
            lines.append(p["caption"])
            lines.append("")
        slide = p.get("ppt_slide")
        if isinstance(slide, dict) and slide.get("bullets"):
            lines.append(f"**📊 {slide.get('slide_title') or '长期投资 PPT 要点'}**：")
            for b in slide["bullets"]:
                lines.append(f"- {b}")
            lines.append("")
        if p.get("key_point"):
            lines.append(f"- **本页重点**：{p['key_point']}")
            lines.append("")
    return "\n".join(lines).strip()


def _markdown_to_pages_backfill(level: int, title: str, markdown: str, comic_title: str) -> list[dict[str, Any]]:
    """Convert a legacy Markdown-only lesson into structured manga textbook pages."""
    sections = re.split(r"(?m)^##\s+", str(markdown or "").strip())
    parsed: list[dict[str, Any]] = []
    for sec in sections[1:]:
        sec_lines = [ln.strip() for ln in sec.splitlines() if ln.strip()]
        if not sec_lines:
            continue
        heading = sec_lines[0][:40]
        body_lines = [re.sub(r"^[*\->\d.\s]+", "", ln) for ln in sec_lines[1:]]
        body_text = " ".join(body_lines).strip()
        if not body_text:
            continue
        parsed.append({
            "title": heading,
            "dialogue": body_text[:72],
            "caption": body_text[:150],
            "key_point": (body_lines[-1] if body_lines else body_text)[:80],
            "visual_prompt": f"young female financial mentor teaching {heading} in sunlit university classroom",
        })
    if len(parsed) >= 3:
        return _normalize_lesson_pages(parsed[:6], level, {"title": comic_title}, {})
    return _fallback_lesson_pages(level, {"title": comic_title}, {})


def _row_to_lesson_dict(
    row: Any,
    db: Any | None = None,
    progress: dict[str, Any] | None = None,
    use_progress_level: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any] | None]:
    row_id, level_raw, title, markdown, comic_title, created_at, quiz_raw, attempt_raw = (
        row[0], row[1], row[2], row[3], row[4], row[5], row[6], row[7]
    )
    pages_raw = row[8] if len(row) > 8 else None
    director_note = (row[9] if len(row) > 9 else None) or ""
    art_style = (row[10] if len(row) > 10 else None) or ""
    comic_prompt = (row[11] if len(row) > 11 else None) or ""
    lv = max(1, min(MAX_LEVEL, int(level_raw)))
    if use_progress_level and progress:
        lv = max(1, min(MAX_LEVEL, int(progress.get("current_level") or lv)))

    quiz_list: list[dict[str, Any]] | None = None
    if quiz_raw:
        try:
            parsed = json.loads(quiz_raw)
            if isinstance(parsed, list) and len(parsed) >= QUIZ_TOTAL:
                quiz_list = parsed[:QUIZ_TOTAL]
        except Exception:
            quiz_list = None
    if quiz_list is None:
        quiz_list = _fallback_quiz(lv, {"title": comic_title or ""}, {})
        if db is not None:
            try:
                db.execute(
                    "UPDATE ai_lessons SET quiz_json = ? WHERE id = ?",
                    (json.dumps(quiz_list, ensure_ascii=False), row_id),
                )
            except Exception:
                pass
    else:
        for idx, q in enumerate(quiz_list):
            if isinstance(q, dict) and not q.get("level"):
                q["level"] = min(MAX_LEVEL, idx + 1)

    pages: list[dict[str, Any]] | None = None
    if pages_raw:
        try:
            parsed_pages = json.loads(pages_raw)
            if isinstance(parsed_pages, list) and len(parsed_pages) >= 3:
                pages = parsed_pages[:6]
        except Exception:
            pages = None
    if pages is None:
        pages = _markdown_to_pages_backfill(lv, title, markdown, comic_title or "")
        if db is not None:
            try:
                db.execute(
                    "UPDATE ai_lessons SET pages_json = ? WHERE id = ?",
                    (json.dumps(pages, ensure_ascii=False), row_id),
                )
            except Exception:
                pass
    else:
        for p in pages:
            if not isinstance(p, dict):
                continue
            if p.get("location"):
                p["location"] = clean_location_label(str(p["location"]))
            def_sp = "mentor" if p.get("mode") == "ppt" else "student"
            p["bubbles"] = normalize_page_bubbles(
                p.get("bubbles"),
                fallback_dialogue=str(p.get("dialogue") or p.get("caption") or ""),
                default_speaker=def_sp,
            )
            p["dialogue"] = " ".join(b["text"] for b in p["bubbles"])[:120]

    attempt: dict[str, Any] | None = None
    if attempt_raw:
        try:
            parsed_att = json.loads(attempt_raw)
            if isinstance(parsed_att, dict):
                attempt = parsed_att
        except Exception:
            attempt = None

    lesson_dict = {
        "id": row_id,
        "level": lv,
        "level_name": LEVELS[lv - 1]["name"],
        "level_topic": LEVELS[lv - 1]["topic"],
        "title": title,
        "director_note": director_note,
        "art_style": art_style,
        "comic_prompt": comic_prompt,
        "markdown": markdown,
        "pages": pages,
        "comic_title": comic_title or "",
        "created_at": created_at,
        "quiz": public_ai_quiz(quiz_list, attempt, row_id, progress=progress),
    }
    return lesson_dict, quiz_list, attempt


def get_latest_lesson(db: Any, username: str) -> dict[str, Any] | None:
    ensure_lesson_schema(db)
    row = db.execute(
        "SELECT id, level, title, markdown, comic_title, created_at, quiz_json, quiz_attempt_json, pages_json, director_note, art_style, comic_prompt "
        "FROM ai_lessons WHERE username = ? ORDER BY id DESC LIMIT 1",
        (username,),
    ).fetchone()
    if not row:
        return None
    prog = get_user_progress(db, username)
    lesson_dict, _, _ = _row_to_lesson_dict(row, db=db, progress=prog, use_progress_level=True)
    return lesson_dict


def _get_raw_quiz(db: Any, username: str, lesson_id: int | None = None) -> tuple[int, list[dict[str, Any]], dict[str, Any] | None] | None:
    ensure_lesson_schema(db)
    if lesson_id is not None:
        row = db.execute(
            "SELECT id, level, title, markdown, comic_title, created_at, quiz_json, quiz_attempt_json, pages_json, director_note, art_style, comic_prompt "
            "FROM ai_lessons WHERE username = ? AND id = ?",
            (username, int(lesson_id)),
        ).fetchone()
    else:
        row = db.execute(
            "SELECT id, level, title, markdown, comic_title, created_at, quiz_json, quiz_attempt_json, pages_json, director_note, art_style, comic_prompt "
            "FROM ai_lessons WHERE username = ? ORDER BY id DESC LIMIT 1",
            (username,),
        ).fetchone()
    if not row:
        return None
    prog = get_user_progress(db, username)
    lesson_dict, quiz_list, attempt = _row_to_lesson_dict(row, db=db, progress=prog, use_progress_level=True)
    return lesson_dict["id"], quiz_list, attempt


def is_generating(username: str) -> bool:
    with _gen_lock:
        return username in _generating


def _save_lesson(
    db: Any,
    username: str,
    level: int,
    title: str,
    markdown: str,
    comic_title: str,
    quiz_list: list[dict[str, Any]],
    pages: list[dict[str, Any]],
    director_note: str = "",
    art_style: str = "",
    comic_prompt: str = "",
) -> int:
    ensure_lesson_schema(db)
    now = datetime.now(timezone.utc).isoformat()
    # Keep previous lessons so users can revisit past manga textbooks in 生成記錄
    cur = db.execute(
        "INSERT INTO ai_lessons(username, level, title, markdown, comic_title, created_at, quiz_json, quiz_attempt_json, pages_json, director_note, art_style, comic_prompt) "
        "VALUES (?,?,?,?,?,?,?,NULL,?,?,?,?)",
        (
            username,
            level,
            title,
            markdown,
            comic_title,
            now,
            json.dumps(quiz_list, ensure_ascii=False),
            json.dumps(pages, ensure_ascii=False),
            director_note or "",
            (art_style or "").strip()[:80],
            (comic_prompt or "").strip()[:800],
        ),
    )
    return int(cur.lastrowid)


def save_comic_record(db: Any, username: str, comic: dict[str, Any]) -> int:
    """Persist a generated 投資漫畫 so users can browse and revisit it in 生成記錄."""
    ensure_lesson_schema(db)
    now = datetime.now(timezone.utc).isoformat()
    panels = comic.get("panels") or []
    for p in panels:
        if isinstance(p, dict) and p.get("image_url"):
            persist_avatar_token(db, str(p["image_url"]))
    cur = db.execute(
        "INSERT INTO ai_comics(username, title, lesson_tip, panels_json, created_at, art_style) VALUES (?,?,?,?,?,?)",
        (
            username,
            str(comic.get("title") or "我的投資實戰課堂漫畫")[:120],
            str(comic.get("lesson") or "")[:300],
            json.dumps(panels, ensure_ascii=False),
            now,
            str(comic.get("art_style") or "").strip()[:80],
        ),
    )
    return int(cur.lastrowid)


def attach_rendered_page_image(
    db: Any,
    username: str,
    kind: str,
    record_id: int,
    page_index: int,
    image_url: str,
    source: str = "live-ai",
) -> bool:
    """Save on-demand rendered page image_url back onto its comic or lesson history record."""
    if not image_url or kind not in ("comic", "lesson"):
        return False
    ensure_lesson_schema(db)
    persist_avatar_token(db, image_url)
    idx = int(page_index)
    if idx < 0:
        return False

    if kind == "comic":
        row = db.execute(
            "SELECT panels_json FROM ai_comics WHERE id = ? AND username = ?",
            (int(record_id), username),
        ).fetchone()
        if not row:
            return False
        try:
            panels = json.loads(row[0])
        except Exception:
            return False
        if not isinstance(panels, list) or idx >= len(panels):
            return False
        panels[idx]["image_url"] = image_url
        panels[idx]["source"] = source or "live-ai"
        db.execute(
            "UPDATE ai_comics SET panels_json = ? WHERE id = ? AND username = ?",
            (json.dumps(panels, ensure_ascii=False), int(record_id), username),
        )
        return True

    row = db.execute(
        "SELECT pages_json FROM ai_lessons WHERE id = ? AND username = ?",
        (int(record_id), username),
    ).fetchone()
    if not row or not row[0]:
        return False
    try:
        pages = json.loads(row[0])
    except Exception:
        return False
    if not isinstance(pages, list) or idx >= len(pages):
        return False
    pages[idx]["image_url"] = image_url
    pages[idx]["source"] = source or "live-ai"
    db.execute(
        "UPDATE ai_lessons SET pages_json = ? WHERE id = ? AND username = ?",
        (json.dumps(pages, ensure_ascii=False), int(record_id), username),
    )
    return True


def list_user_ai_library(db: Any, username: str, limit: int = 60) -> dict[str, Any]:
    """List unified 投資漫畫 & AI 漫畫教材 creation history for `username`."""
    ensure_lesson_schema(db)
    comics = db.execute(
        "SELECT id, title, lesson_tip, panels_json, created_at FROM ai_comics WHERE username = ? ORDER BY id DESC LIMIT ?",
        (username, int(limit)),
    ).fetchall()
    lessons = db.execute(
        "SELECT id, level, title, comic_title, pages_json, created_at FROM ai_lessons WHERE username = ? ORDER BY id DESC LIMIT ?",
        (username, int(limit)),
    ).fetchall()

    latest_lesson_id = lessons[0][0] if lessons else None
    merged: list[dict[str, Any]] = []

    for cid, ctitle, ctip, panels_raw, created_at in comics:
        try:
            panels = json.loads(panels_raw) if panels_raw else []
        except Exception:
            panels = []
        cover = (panels[0].get("image_url") if panels and isinstance(panels[0], dict) else "") or "/static/images/advisor/shinkai_base.png"
        merged.append({
            "kind": "comic",
            "id": cid,
            "title": ctitle,
            "subtitle": ctip or "",
            "level": None,
            "level_name": "",
            "page_count": len(panels),
            "cover_url": cover,
            "is_current_lesson": False,
            "created_at": created_at,
        })

    for lid, lv_raw, ltitle, comic_title, pages_raw, created_at in lessons:
        lv = max(1, min(MAX_LEVEL, int(lv_raw)))
        try:
            pages = json.loads(pages_raw) if pages_raw else []
        except Exception:
            pages = []
        cover = (pages[0].get("image_url") if pages and isinstance(pages[0], dict) else "") or "/static/images/advisor/shinkai_base.png"
        merged.append({
            "kind": "lesson",
            "id": lid,
            "title": ltitle,
            "subtitle": f"對應漫畫：《{comic_title}》" if comic_title else LEVELS[lv - 1]["topic"],
            "level": lv,
            "level_name": LEVELS[lv - 1]["name"],
            "page_count": len(pages) or 5,
            "cover_url": cover,
            "is_current_lesson": (lid == latest_lesson_id),
            "created_at": created_at,
        })

    merged.sort(key=lambda x: (str(x.get("created_at") or ""), int(x.get("id") or 0)), reverse=True)
    return {
        "items": merged[:limit],
        "counts": {
            "all": len(comics) + len(lessons),
            "comic": len(comics),
            "lesson": len(lessons),
        },
    }


def get_user_ai_library_item(db: Any, username: str, kind: str, item_id: int) -> dict[str, Any] | None:
    """Fetch a full historical 投資漫畫 or AI 漫畫教材 owned by `username`."""
    ensure_lesson_schema(db)
    if kind == "comic":
        row = db.execute(
            "SELECT id, title, lesson_tip, panels_json, created_at, art_style FROM ai_comics WHERE id = ? AND username = ?",
            (int(item_id), username),
        ).fetchone()
        if not row:
            return None
        try:
            panels = json.loads(row[3]) if row[3] else []
        except Exception:
            panels = []
        return {
            "kind": "comic",
            "id": row[0],
            "title": row[1],
            "lesson": row[2] or "",
            "panels": panels,
            "created_at": row[4],
            "art_style": row[5] or "",
        }
    if kind == "lesson":
        row = db.execute(
            "SELECT id, level, title, markdown, comic_title, created_at, quiz_json, quiz_attempt_json, pages_json, director_note, art_style, comic_prompt "
            "FROM ai_lessons WHERE id = ? AND username = ?",
            (int(item_id), username),
        ).fetchone()
        if not row:
            return None
        prog = get_user_progress(db, username)
        lesson_dict, _, _ = _row_to_lesson_dict(row, db=db, progress=prog, use_progress_level=False)
        return {"kind": "lesson", **lesson_dict}
    return None


def delete_user_ai_library_item(db: Any, username: str, kind: str, item_id: int) -> bool:
    """Delete one historical 投資漫畫 or AI 漫畫教材 strictly owned by `username`."""
    ensure_lesson_schema(db)
    if kind == "comic":
        before = db.execute("SELECT COUNT(*) FROM ai_comics WHERE id = ? AND username = ?", (int(item_id), username)).fetchone()[0]
        db.execute("DELETE FROM ai_comics WHERE id = ? AND username = ?", (int(item_id), username))
        after = db.execute("SELECT COUNT(*) FROM ai_comics WHERE id = ? AND username = ?", (int(item_id), username)).fetchone()[0]
        return after < before
    if kind == "lesson":
        before = db.execute("SELECT COUNT(*) FROM ai_lessons WHERE id = ? AND username = ?", (int(item_id), username)).fetchone()[0]
        db.execute("DELETE FROM ai_lessons WHERE id = ? AND username = ?", (int(item_id), username))
        after = db.execute("SELECT COUNT(*) FROM ai_lessons WHERE id = ? AND username = ?", (int(item_id), username)).fetchone()[0]
        return after < before
    return False


def save_recommendations(
    db: Any,
    username: str,
    positions: list[dict[str, Any]] | None,
    portfolio_summary: str,
    items: list[dict[str, Any]],
    *,
    lesson_id: int | None = None,
    level: int = 1,
) -> dict[str, Any]:
    """Persist the user's current round of 3 recommended stocks and baseline holding quantities."""
    ensure_lesson_schema(db)
    now_iso = datetime.now(timezone.utc).isoformat()
    now_epoch = time.time()
    qmap = _qty_map(positions)
    stored_items = [
        {
            "symbol": it["symbol"],
            "name": it["name"],
            "sector": it["sector"],
            "reason": it["reason"],
            "baseline_qty": int(qmap.get(it["symbol"], 0)),
        }
        for it in items[:3]
    ]
    payload = {
        "round_id": f"r_{int(now_epoch * 1000)}",
        "created_epoch": now_epoch,
        "portfolio_summary": portfolio_summary,
        "items": stored_items,
    }
    db.execute(
        "INSERT OR REPLACE INTO ai_recommendations(username, lesson_id, level, recs_json, updated_at) "
        "VALUES (?,?,?,?,?)",
        (username, lesson_id, int(level), json.dumps(payload, ensure_ascii=False), now_iso),
    )
    return payload


def _next_level(prev_level: int | None, story: dict[str, Any]) -> int:
    """Return locked current level (never auto-upgrades on generation; only quiz passes advance levels)."""
    if prev_level is None:
        return 1
    return max(1, min(MAX_LEVEL, int(prev_level)))


def _fallback_lesson(level: int, comic: dict[str, Any], story: dict[str, Any]) -> tuple[str, str]:
    info = LEVELS[max(1, min(MAX_LEVEL, int(level))) - 1]
    positions = story.get("positions") or []
    syms = "、".join(str(p.get("symbol")) for p in positions[:5] if p.get("symbol")) or "暂无持仓"
    comic_lesson = str(comic.get("lesson") or "").strip()
    title = f"Lv.{level} {info['name']}：{info['topic']}"
    md = (
        f"# {title}\n\n"
        f"> 本课根据你刚看完的漫画《{comic.get('title') or '投资课堂'}》生成。\n\n"
        f"## 第一步：回顾漫画重点\n\n{comic_lesson or '漫画里老师指出了你组合中最需要注意的问题。'}\n\n"
        f"## 第二步：看看你的组合\n\n- 当前持仓：{syms}\n- 想一想：哪一只占比最大？如果它下跌 20%，总资产会少多少？\n\n"
        f"## 第三步：本级核心概念（{info['topic']}）\n\n"
        "- 先弄清楚每只股票为什么买，写下一句买入理由。\n"
        "- 单只股票建议不超过总资产的 15%～30%。\n"
        "- 用宽基 ETF（如 SPY、QQQ）做底仓，可以降低单一公司风险。\n\n"
        "## 第四步：动手练习\n\n1. 先完成当前 Lv.1→Lv.3 对应关卡的小测题（答对才升级）。\n"
        "2. 答对 Lv.3 题目后，到「推荐／加成」买入 AI 推荐股票（上限计入 USD 100,000），可享该股 +1% 收益加成。\n\n"
        "## 小结\n\n答对当前等级小测即可逐级解锁下一关，扎实掌握长期投资纪律。\n"
    )
    return title, md


def _fallback_director_plan(level: int, comic: dict[str, Any], story: dict[str, Any]) -> dict[str, Any]:
    lv = max(1, min(MAX_LEVEL, int(level)))
    info = LEVELS[lv - 1]
    lt_concept = _LEVEL_LONG_TERM_CONCEPTS.get(lv, "长期分散与时间复利")
    held = _held_symbols(story.get("positions"))
    syms = "、".join(held[:4]) if held else "现金观望中"
    return {
        "level": lv,
        "director_note": f"结合你当前持仓（{syms}）与近期心理状态，本课以真实生活情景引入，并用两页 PPT 重点拆解「{lt_concept}」。",
        "long_term_concept": lt_concept,
        "lesson_title": f"Lv.{lv} {info['name']}：{lt_concept[:18]}",
        "outline": [
            {"page": 1, "mode": "story", "location": "香港大学宿舍・深夜", "beat": "夜里看美股波动产生短线焦虑"},
            {"page": 2, "mode": "story", "location": "校园露天咖啡桌・午后", "beat": "和理财导师对话梳理长期投资目标"},
            {"page": 3, "mode": "ppt", "location": "理财导师研讨室・投影幕", "slide_focus": f"PPT 第1页：{lt_concept}"},
            {"page": 4, "mode": "ppt", "location": "理财导师研讨室・投影幕", "slide_focus": "PPT 第2页：回撤数学与跨行业长期底仓"},
            {"page": 5, "mode": "story", "location": "维港黄昏步道・课后行动", "beat": "心态安定下来，去完成小测与3选1建仓"},
        ],
    }


def _extract_json_obj(raw: str) -> dict[str, Any] | None:
    cleaned = re.sub(r"<think>[\s\S]*?</think>", "", raw or "")
    m = re.search(r"\{[\s\S]*\}", cleaned)
    if not m:
        return None
    blob = m.group(0)
    try:
        obj = json.loads(blob)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        fixed = re.sub(r",\s*([}\]])", r"\1", blob)
        obj = json.loads(fixed)
        return obj if isinstance(obj, dict) else None


_STORY_LOCATIONS = [
    "港大宿舍・深夜", "校园烘焙咖啡厅", "叮叮车上层靠窗", "天星小轮甲板",
    "茶餐厅卡座", "独立书店木桌旁", "大学天台花园", "维港夜跑休息长椅",
    "便利店深夜吧台", "图书馆玻璃自习区", "美术馆休闲中庭", "雨天校园连廊",
]
_PPT_VENUES = ["创客玻璃白板室", "咖啡馆投影角落", "图书馆研讨室", "导师工作室大屏"]
_PPT_SLOT_PAIRS = [(2, 4), (3, 4), (2, 3), (3, 5)]


def _default_comic_prompt_from_textbook(title: str, pages: list[dict[str, Any]], style_label: str = "新海诚风") -> str:
    """Deterministic fallback manga master prompt synthesized from finished textbook pages."""
    locs = [str(p.get("location") or "").strip() for p in pages if isinstance(p, dict) and p.get("location")]
    kps = [str(p.get("key_point") or "").strip() for p in pages if isinstance(p, dict) and p.get("key_point")]
    loc_str = " → ".join(dict.fromkeys(locs[:4])) or "校园日常与研讨室"
    kp_str = kps[0][:40] if kps else "风险分散与长期复利"
    return (
        f"围绕教材《{title[:28]}》创作{style_label}漫画：沿着「{loc_str}」多场景切换，"
        f"用丰富镜头景别与人物互动演绎「{kp_str}」，搭配研讨室 PPT 对比让新手一目了然。"
    )[:220]


def _stage1_advisor_author_textbook_and_quiz(
    level_hint: int,
    prev_lesson: dict[str, Any] | None,
    comic: dict[str, Any],
    story: dict[str, Any],
    cfg: dict[str, Any],
    art_style: str = "",
    advisor_prompt: str = "",
) -> dict[str, Any] | None:
    """Stage 1 (AI 顾问教学决策与教材/小测编写): decides topic & level, writes 5-page textbook, strictly 3 questions & 3 picks."""
    from .cloud_store import group_recent_chat_turns
    from .comic_avatar import resolve_art_style

    rng = secrets.SystemRandom()
    _, style_label = resolve_art_style(art_style)
    clean_advisor_prompt = (advisor_prompt or "").strip()[:800]
    picked_story_locs = rng.sample(_STORY_LOCATIONS, 3)
    ppt_venue = rng.choice(_PPT_VENUES)
    ppt_slots = rng.choice(_PPT_SLOT_PAIRS)

    positions = story.get("positions") or []
    held_set = set(_held_symbols(positions))
    candidate_symbols = [u["symbol"] for u in UNIVERSE if u["symbol"] not in held_set][:36]
    from .ai_agent import build_holding_analysis_digest
    holding_analysis = comic.get("holding_analysis") if isinstance(comic.get("holding_analysis"), dict) else build_holding_analysis_digest(positions, story.get("total") or {}, max_holdings=5, fetch_external=True)
    levels_desc = "；".join(
        f"Lv.{l['level']} {l['name']}（{l['topic']} -> 长期重点：{_LEVEL_LONG_TERM_CONCEPTS[l['level']]}）"
        for l in LEVELS
    )
    recent_turns, _ = group_recent_chat_turns(story.get("recent_conversations") or [], max_turns=10)
    recent_chats_flat = [
        {"role": c.get("role"), "text": str(c.get("text") or "")[:100]}
        for turn_msgs in recent_turns
        for c in turn_msgs
    ]

    prev_level = prev_lesson["level"] if prev_lesson else None
    prev_summary = None
    if prev_lesson:
        pq = prev_lesson.get("quiz") or {}
        patt = pq.get("attempt") if isinstance(pq.get("attempt"), dict) else None
        prev_summary = {
            "level": prev_lesson.get("level"),
            "title": prev_lesson.get("title"),
            "quiz_score": f"{patt.get('score')}/{patt.get('total')}" if patt else "未提交",
        }

    payload = json.dumps(
        {
            "previous_level": prev_level,
            "previous_lesson_summary": prev_summary,
            "suggested_level": level_hint,
            "art_style": style_label,
            "advisor_prompt_directive": clean_advisor_prompt,
            "random_story_locations": picked_story_locs,
            "random_ppt_venue": ppt_venue,
            "random_ppt_pages": list(ppt_slots),
            "comic_title": comic.get("title"),
            "comic_lesson": comic.get("lesson"),
            "holding_analysis": holding_analysis,
            "total": story.get("total"),
            "positions": positions[:6],
            "held_symbols": sorted(held_set),
            "candidate_symbols_for_recommendations": candidate_symbols,
            "recent_trades": (story.get("recent_trades") or [])[:6],
            "recent_10_dialogues": recent_chats_flat,
        },
        ensure_ascii=False,
        default=str,
    )
    system = (
        f"你是【Stage 1：Evelyn AI 理财顾问兼主讲导师】。全程使用标准普通话（简体中文，不要粤语）。\n"
        "你的职责是自主决定本课「教什么内容」与「小测怎么考」——先看 `holding_analysis`（含用户持仓公司最近真实新闻、基本面 P/E/市值/股息率/涨跌、整体持仓风格、1 句优点、1 句缺点）与持仓/对话记录：\n"
        f"课程共 3 级体系：{levels_desc}\n"
        f"【严格等级纪律】用户必须答对当前关卡题目才能升级！本课固定为 Lv.{level_hint}，绝对不可擅自跳级！\n"
        "【最高优先级】若输入中 `advisor_prompt_directive` 非空，必须优先遵循其中的教学要求。\n"
        "【教材必须严格按以下 4 步核心逻辑展开（非常重要！）】：\n"
        "  (a) **最近的新闻怎么影响持仓公司基本面**：引用 `holding_analysis.holdings[].recent_news` 真实标题（无新闻则如实说明，严禁编造），结合 `fundamentals` 讲解新闻如何影响营收、利润率、估值或护城河；\n"
        "  (b) **总结整体持仓风格 + 1 句优点 + 1 句缺点**：与漫画分析保持呼应；\n"
        "  (c) **针对该缺点回答具体应该怎么改善**：给出清晰可执行的比例调整、行业对冲或纪律方案；\n"
        "  (d) **推荐 3 只尚未持有的美股**（`recommendations`）：每一只都必须明确说明它如何帮助改善上面的缺点！\n"
        "创作要求：\n"
        f"1. level 与 director_note：保持 level 为 {level_hint}，并用 80 字以内写明「整体持仓风格 + 1句优点 + 1句缺点 + 改善重点」。\n"
        "2. pages（5 页教材正文）：标题依次以「第一步：…」「第二步：…」开头，每页包含 mode(\"story\" 或 \"ppt\")、location(最多8字，禁止括号说明)、title、bubbles、caption、key_point。\n"
        f"   - 建议安排：第 1 页【story】看持仓公司最近新闻；第 2 页【story/ppt】拆解新闻如何影响基本面；第 3 页【ppt】汇总整体持仓风格 + 1句优点 + 1句缺点；第 4 页【ppt】针对缺点讲清具体怎么改善；第 5 页【story】落地推荐 3 只互补美股！\n"
        f"   - 其中 ppt 页必须附带完整 ppt_slide 对象（地点参考：{ppt_venue}）：\n"
        "     {\"deck_tag\":\"持仓诊断·PPT课件\",\"slide_title\":\"清晰副标题\",\"metric_left\":{\"label\":\"优点/现状\",\"value\":\"真实数据\"},\"metric_right\":{\"label\":\"缺点/改善目标\",\"value\":\"清晰目标\"},\"bullets\":[\"要点1\",\"要点2\",\"要点3\"]}\n"
        "   - bubbles 对话气泡规则：story 页放 2~3 个超短气泡，ppt 页放 1~2 个超短气泡，每句 6~16 字纯口语，格式 [{\"speaker\":\"student\"|\"mentor\",\"text\":\"...\"}]，严禁写括号动作描写或说话人前缀！\n"
        f"3. questions（严格输出恰好 {QUIZ_TOTAL} 道单选题，每个等级分配 1 题，共 3 题！）：\n"
        "   - 第 1 题对应 Lv.1 入门难度、第 2 题对应 Lv.2 进阶难度、第 3 题对应 Lv.3 高阶实战难度；每题 A/B/C/D 四选一、answer、explain。\n"
        "4. recommendations（3 只美股）：从 candidate_symbols_for_recommendations 挑 3 只尚未持有的美股，说明它们如何针对缺点补强组合，并写一句 portfolio_summary。\n"
        "注意：本阶段专注写好教材文字、PPT 数据、3 道分等级小测题与 3 只选股，不需要编造英文绘图 prompt（下一阶段会专门根据你写完的教材来推导漫画提示词）。\n"
        "严格输出纯 JSON（不要代码块）："
        f'{{"level":{level_hint},"director_note":"80字内风格+优点+缺点+改善重点","title":"本课教材标题","pages":[{{"mode":"story","location":"叮叮车靠窗","title":"第一步：…","bubbles":[{{"speaker":"student","text":"6~16字短句"}}],"caption":"旁白与动作描写","key_point":"本页重点"}}],"questions":[...Lv1/Lv2/Lv3各1题共3题...],"portfolio_summary":"...","recommendations":[{{"symbol":"SPY","name":"标普500 ETF","sector":"宽基ETF","reason":"..."}}]}}'
    )
    try:
        r = requests.post(
            f"{cfg['base_url']}/chat/completions",
            headers={"Authorization": f"Bearer {cfg['api_key']}", "Content-Type": "application/json"},
            json={
                "model": cfg["model"],
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": payload}],
                "response_format": {"type": "json_object"},
                "temperature": 0.72,
                "max_tokens": 3400,
            },
            timeout=50,
        )
        if r.status_code != 200:
            log.warning("Stage 1 textbook authoring HTTP %s: %s", r.status_code, (r.text or "")[:200])
            return None
        raw = ((r.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        data = _extract_json_obj(raw)
        if not isinstance(data, dict):
            return None
        data["level"] = max(1, min(MAX_LEVEL, int(level_hint)))
        return data
    except Exception as exc:  # noqa: BLE001
        log.warning("Stage 1 textbook authoring failed: %s", exc)
        return None


def _stage2_derive_manga_prompts_from_textbook(
    title: str,
    director_note: str,
    pages: list[dict[str, Any]],
    cfg: dict[str, Any] | None,
    art_style: str = "",
) -> tuple[str, list[dict[str, Any]]]:
    """Stage 2 (先读完教材，再推导出总漫画提示词 + 每页分镜英文画面提示词)."""
    from .comic_avatar import resolve_art_style

    _, style_label = resolve_art_style(art_style)
    default_master = _default_comic_prompt_from_textbook(title, pages, style_label=style_label)

    if not cfg or not cfg.get("enabled"):
        return default_master, pages

    textbook_digest = {
        "art_style": style_label,
        "textbook_title": title,
        "advisor_teaching_goal": director_note,
        "finished_pages": [
            {
                "page": p.get("page"),
                "mode": p.get("mode"),
                "location": p.get("location"),
                "title": p.get("title"),
                "dialogue": p.get("dialogue"),
                "caption": p.get("caption"),
                "key_point": p.get("key_point"),
            }
            for p in pages
        ],
    }
    system = (
        f"你是【Stage 2：漫画提示词与分镜导演 Agent】（当前指定画风：{style_label}）。\n"
        "AI 顾问刚刚已经定稿了完整的 5 页教材正文。请你先认真通读这份教材（finished_pages 与 advisor_teaching_goal），\n"
        "然后【完全根据教材已经写好的内容】构思并输出：\n"
        "1. `comic_prompt`：一段 45~110 字的简体中文「漫画创作总提示词」（总结整套教材的核心画面叙事线索、场景转换、人物情感反差与画风要点，方便用户阅读或后续投资漫画复用）。\n"
        "2. `page_prompts`：针对每一页教材（page 1..N），设计一条对应的简短英文画面绘图提示词 `visual_prompt`：\n"
        "   - 必须忠实还原该页教材的 location 与 caption 动作；\n"
        "   - **每一页必须刻意切换不同摄影景别**（如 overhead top-down / over-the-shoulder / low-angle wide / extreme close-up / two-shot medium），加入具体道具互动（咖啡杯、手机屏幕、餐巾纸草图、PPT 大屏、地铁扶手等）；\n"
        "   - 如果是 ppt 页，描述年轻女理财导师站在发光大屏图表旁讲解，严禁在图中写字或气泡。\n"
        "严格输出纯 JSON（不要代码块）："
        '{"comic_prompt":"45~110字中文漫画总提示词","page_prompts":[{"page":1,"visual_prompt":"..."},{"page":2,"visual_prompt":"..."}]}'
    )
    try:
        r = requests.post(
            f"{cfg['base_url']}/chat/completions",
            headers={"Authorization": f"Bearer {cfg['api_key']}", "Content-Type": "application/json"},
            json={
                "model": cfg["model"],
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": json.dumps(textbook_digest, ensure_ascii=False)},
                ],
                "response_format": {"type": "json_object"},
                "temperature": 0.72,
                "max_tokens": 1100,
            },
            timeout=28,
        )
        if r.status_code == 200:
            raw = ((r.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            parsed = _extract_json_obj(raw)
            if isinstance(parsed, dict):
                master = str(parsed.get("comic_prompt") or "").strip()[:300] or default_master
                by_page: dict[int, str] = {}
                for item in (parsed.get("page_prompts") or []):
                    if isinstance(item, dict) and item.get("visual_prompt"):
                        try:
                            pno = int(item.get("page") or 0)
                            by_page[pno] = str(item["visual_prompt"]).strip()[:240]
                        except Exception:
                            pass
                for idx, pg in enumerate(pages):
                    pnum = int(pg.get("page") or (idx + 1))
                    if pnum in by_page:
                        pg["visual_prompt"] = by_page[pnum]
                return master, pages
        else:
            log.warning("Stage 2 manga prompt derivation HTTP %s: %s", r.status_code, (r.text or "")[:200])
    except Exception as exc:  # noqa: BLE001
        log.warning("Stage 2 manga prompt derivation failed: %s", exc)
    return default_master, pages


def _llm_lesson(
    level_hint: int,
    prev_lesson: dict[str, Any] | None,
    comic: dict[str, Any],
    story: dict[str, Any],
    art_style: str = "",
    advisor_prompt: str = "",
) -> tuple[int, str, str, list[dict[str, Any]], list[dict[str, Any]], str, list[dict[str, Any]], str, str] | None:
    """Two-stage pipeline:
    1) AI Advisor decides topic & authors textbook + 3 quiz questions + 3 stock picks;
    2) Prompt Director reads the finished textbook and derives the manga master prompt + per-page visuals.
    """
    from .ai_agent import get_deepseek_config

    cfg = get_deepseek_config()
    if not cfg.get("enabled"):
        return None
    data = _stage1_advisor_author_textbook_and_quiz(
        level_hint, prev_lesson, comic, story, cfg, art_style=art_style, advisor_prompt=advisor_prompt,
    )
    if not data:
        return None
    lv = max(1, min(MAX_LEVEL, int(level_hint)))
    director_note = str(data.get("director_note") or "").strip()[:160]
    title = str(data.get("title") or data.get("lesson_title") or "").strip() or LEVELS[lv - 1]["topic"]
    pages = _normalize_lesson_pages(data.get("pages"), lv, comic, story)
    comic_prompt, pages = _stage2_derive_manga_prompts_from_textbook(
        title, director_note, pages, cfg, art_style=art_style,
    )
    raw_md = str(data.get("markdown") or "").strip()
    if len(raw_md) >= 80 and "第一步" in raw_md:
        md = raw_md
    else:
        md = _pages_to_markdown(title, str(comic.get("title") or ""), pages, director_note=director_note)
    quiz_list = _normalize_quiz(data.get("questions"), lv, comic, story)
    summary, recs = _normalize_recommendations(
        data.get("recommendations"),
        story.get("positions") or [],
        raw_summary=str(data.get("portfolio_summary") or ""),
    )
    return lv, title, md, pages, quiz_list, summary, recs, director_note, comic_prompt


def _llm_recommendations(positions: list[dict[str, Any]] | None, total: dict[str, Any] | None, level: int = 1) -> tuple[str, list[dict[str, Any]]]:
    """Ask DeepSeek for 3 unheld US stocks tailored to current holdings; falls back cleanly when offline."""
    from .ai_agent import get_deepseek_config

    cfg = get_deepseek_config()
    if not cfg.get("enabled"):
        return _fallback_recommendations(positions)

    held_set = set(_held_symbols(positions))
    candidates = [u["symbol"] for u in UNIVERSE if u["symbol"] not in held_set][:40]
    payload = json.dumps(
        {
            "level": level,
            "total": total or {},
            "positions": (positions or [])[:8],
            "held_symbols": sorted(held_set),
            "candidate_symbols": candidates,
        },
        ensure_ascii=False,
        default=str,
    )
    system = (
        "你是模拟美股交易平台的 AI 投顾导师。请用标准普通话（简体中文，不要粤语）分析用户当前持仓与现金，"
        "从 candidate_symbols 中挑选 3 只用户尚未持有的美股（3 选 1 练习：用来分散风险或补强板块）。"
        "严格输出纯 JSON（不要代码块）："
        '{"portfolio_summary":"一句持仓结构诊断","recommendations":[{"symbol":"SPY","name":"标普500 ETF","sector":"宽基ETF","reason":"针对目前持仓的推荐理由(45字内)"}]}'
    )
    try:
        r = requests.post(
            f"{cfg['base_url']}/chat/completions",
            headers={"Authorization": f"Bearer {cfg['api_key']}", "Content-Type": "application/json"},
            json={
                "model": cfg["model"],
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": payload}],
                "temperature": 0.5,
                "max_tokens": 700,
            },
            timeout=22,
        )
        if r.status_code == 200:
            raw = ((r.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            raw = re.sub(r"<think>[\s\S]*?</think>", "", raw)
            m = re.search(r"\{[\s\S]*\}", raw)
            if m:
                parsed = json.loads(m.group(0))
                return _normalize_recommendations(
                    parsed.get("recommendations"),
                    positions,
                    raw_summary=str(parsed.get("portfolio_summary") or ""),
                )
    except Exception as exc:  # noqa: BLE001
        log.warning("AI standalone recommendations failed: %s", exc)
    return _fallback_recommendations(positions)


def generate_lesson_from_comic(
    db: Any,
    username: str,
    comic: dict[str, Any],
    story: dict[str, Any],
    art_style: str = "",
    advisor_prompt: str = "",
) -> dict[str, Any]:
    """Generate + persist a new personalised manga textbook lesson, its 5-question quiz, and 3 stock recommendations."""
    from .comic_avatar import generate_classroom_comic_page, resolve_art_style

    brief = get_generator_brief(db, username)
    brief_applies = bool(brief and brief.get("target") in ("lesson", "both"))
    clean_art_style = (
        art_style
        or str(comic.get("art_style") or "")
        or (brief["art_style"] if brief_applies else "")
    ).strip()[:80]
    clean_advisor_prompt = (
        advisor_prompt
        or (brief["prompt_text"] if brief_applies else "")
    ).strip()[:800]
    _, style_label = resolve_art_style(clean_art_style)

    prog = get_user_progress(db, username)
    hint = max(1, min(MAX_LEVEL, int(prog["current_level"])))
    prev = get_latest_lesson(db, username)
    positions = story.get("positions") or []

    res = _llm_lesson(
        hint, prev, comic, story, art_style=clean_art_style, advisor_prompt=clean_advisor_prompt,
    )
    if res:
        _, title, md, pages, quiz_list, summary, recs, director_note, comic_prompt = res
        level = hint
    else:
        level = hint
        plan = _fallback_director_plan(level, comic, story)
        director_note = plan["director_note"]
        title, md = _fallback_lesson(level, comic, story)
        pages = _fallback_lesson_pages(level, comic, story)
        quiz_list = _fallback_quiz(level, comic, story)
        summary, recs = _fallback_recommendations(positions)
        comic_prompt = _default_comic_prompt_from_textbook(title, pages, style_label=style_label)

    # Render page 1 illustration immediately using its real-life story (or ppt) scene_mode and custom art_style
    if pages and not pages[0].get("image_url"):
        try:
            p1 = generate_classroom_comic_page(
                pages[0].get("visual_prompt") or pages[0].get("caption") or "",
                page_num=1,
                scene_mode=pages[0].get("mode") or "story",
                art_style=clean_art_style,
            )
            if p1 and p1.get("image_url"):
                pages[0]["image_url"] = p1["image_url"]
                pages[0]["source"] = p1.get("source") or "live-ai"
                persist_avatar_token(db, pages[0]["image_url"])
        except Exception as exc:  # noqa: BLE001
            log.warning("Lesson page 1 illustration render failed: %s", exc)

    lesson_id = _save_lesson(
        db, username, level, title, md, str(comic.get("title") or ""), quiz_list, pages,
        director_note=director_note,
        art_style=clean_art_style,
        comic_prompt=comic_prompt,
    )
    # Sync textbook-derived comic prompt so subsequent comic strip generation can reuse it seamlessly
    if comic_prompt and not (brief and brief.get("target") == "both"):
        save_generator_brief(
            db,
            username,
            prompt_text=comic_prompt,
            target="comic",
            art_style=clean_art_style,
            suggestions=director_note,
        )
    save_recommendations(
        db,
        username,
        positions,
        summary,
        recs,
        lesson_id=lesson_id,
        level=level,
    )
    return get_latest_lesson(db, username) or {}


def schedule_lesson_generation(
    db: Any,
    username: str,
    comic: dict[str, Any],
    story: dict[str, Any],
    on_done=None,
    art_style: str = "",
    advisor_prompt: str = "",
) -> None:
    """Run lesson generation in the background so the comic is not delayed."""
    with _gen_lock:
        if username in _generating:
            return
        _generating.add(username)

    clean_art_style = (art_style or str(comic.get("art_style") or "")).strip()[:80]
    clean_advisor_prompt = (advisor_prompt or "").strip()[:800]

    def _run():
        try:
            generate_lesson_from_comic(
                db, username, comic, story,
                art_style=clean_art_style,
                advisor_prompt=clean_advisor_prompt,
            )
            if on_done:
                on_done()
        except Exception as exc:  # noqa: BLE001
            log.warning("Background lesson generation error: %s", exc)
        finally:
            with _gen_lock:
                _generating.discard(username)

    threading.Thread(target=_run, daemon=True).start()


def submit_ai_lesson_quiz(db: Any, username: str, answers: dict[str, Any], lesson_id: int | None = None) -> dict[str, Any]:
    """Grade answers for Lv.1 -> Lv.2 -> Lv.3 (1 Q per level, 3 total); level ONLY advances on right answer."""
    if not isinstance(answers, dict):
        raise ValueError("answers 必須係物件 {qId: 'A'|...}")
    raw = _get_raw_quiz(db, username, lesson_id=lesson_id)
    if not raw:
        raise ValueError("請先生成專屬教材後再作答")
    lesson_id, quiz_list, prev_att = raw
    prog = get_user_progress(db, username)

    q_by_lv: dict[int, dict[str, Any]] = {}
    q_by_id: dict[str, dict[str, Any]] = {}
    for idx, q in enumerate(quiz_list[:QUIZ_TOTAL]):
        qlv = max(1, min(MAX_LEVEL, int(q.get("level") or (idx + 1))))
        q["level"] = qlv
        q_by_lv[qlv] = q
        q_by_id[str(q["id"])] = q

    cleaned: dict[str, str] = {}
    for k, v in answers.items():
        qid = str(k)
        val = str(v or "").strip().upper()
        if qid in q_by_id and val:
            cleaned[qid] = val

    start_lv = max(1, min(MAX_LEVEL, int(prog["current_level"])))
    active_q = q_by_lv.get(start_lv)
    if not active_q:
        raise ValueError("教材小測題目不完整，請重新生成")

    if active_q["id"] not in cleaned:
        raise ValueError(f"請作答 Lv.{start_lv} 的題目")

    lv_passed = {
        1: bool(prog["lv1_passed"]),
        2: bool(prog["lv2_passed"]),
        3: bool(prog["lv3_passed"]),
    }

    prev_details_by_id: dict[str, dict[str, Any]] = {}
    merged_answers: dict[str, str] = {}
    if isinstance(prev_att, dict):
        for k, v in (prev_att.get("answers") or {}).items():
            if k in q_by_id and v:
                merged_answers[str(k)] = str(v).strip().upper()
        for d in (prev_att.get("details") or []):
            if isinstance(d, dict) and d.get("id"):
                prev_details_by_id[str(d["id"])] = d

    cur_lv = start_lv
    last_ok = False
    graded_any = False

    # Grade current level first; if caller passed multiple levels in one batch and got each right, step up sequentially
    for check_lv in range(start_lv, MAX_LEVEL + 1):
        q = q_by_lv.get(check_lv)
        if not q or q["id"] not in cleaned:
            break
        graded_any = True
        qid = q["id"]
        given = cleaned[qid]
        correct = str(q.get("answer") or "").upper()
        ok = bool(given) and given == correct
        merged_answers[qid] = given
        prev_details_by_id[qid] = {
            "id": qid,
            "level": check_lv,
            "correct": ok,
            "answer": correct if ok else "",
            "explain": q.get("explain") or "",
        }
        last_ok = ok
        if ok:
            lv_passed[check_lv] = True
            cur_lv = min(MAX_LEVEL, check_lv + 1)
        else:
            cur_lv = check_lv
            break

    if not graded_any:
        raise ValueError(f"請作答 Lv.{start_lv} 的題目")

    new_prog = _set_user_progress(
        db,
        username,
        current_level=cur_lv,
        lv1_passed=lv_passed[1],
        lv2_passed=lv_passed[2],
        lv3_passed=lv_passed[3],
    )

    ordered_details = [prev_details_by_id[q["id"]] for q in quiz_list if q["id"] in prev_details_by_id]
    overall_passed_count = int(new_prog["lv1_passed"]) + int(new_prog["lv2_passed"]) + int(new_prog["lv3_passed"])
    now_iso = datetime.now(timezone.utc).isoformat()
    attempt = {
        "lesson_id": lesson_id,
        "score": 1 if last_ok else 0,
        "total": 1,
        "passScore": 1,
        "passed": bool(last_ok),
        "overall_passed_count": overall_passed_count,
        "overall_total": MAX_LEVEL,
        "previous_level": start_lv,
        "current_level": new_prog["current_level"],
        "leveled_up": new_prog["current_level"] > start_lv,
        "lv3_passed": new_prog["lv3_passed"],
        "level_passed": {
            "1": new_prog["lv1_passed"],
            "2": new_prog["lv2_passed"],
            "3": new_prog["lv3_passed"],
        },
        "answers": merged_answers,
        "details": ordered_details,
        "submittedAtIso": now_iso,
    }
    db.execute(
        "UPDATE ai_lessons SET level = ?, quiz_attempt_json = ? WHERE id = ? AND username = ?",
        (new_prog["current_level"], json.dumps(attempt, ensure_ascii=False), lesson_id, username),
    )
    return attempt


_SPOILER_PATTERNS = (
    re.compile(r"(?:正确)?(?:答案|正确选项|应该选|直接选|建议选|请选|选对)\s*(?:是|为|：|:)?\s*[A-Da-d](?![A-Za-z0-9])", re.I),
    re.compile(r"选\s*[A-Da-d]\s*(?:项|选项|即可|就对|正确)", re.I),
    re.compile(r"(?:选项|答案)\s*[A-Da-d]\s*(?:是|为)?(?:正确|对的)", re.I),
)


def _strip_answer_spoiler(text: str, correct_key: str = "") -> str:
    """Remove any direct answer-letter leaks (e.g. '选B' / '答案是A') from quiz hint strings."""
    s = str(text or "").strip()
    for pat in _SPOILER_PATTERNS:
        s = pat.sub("先思考底层逻辑", s)
    if correct_key and len(correct_key) == 1 and correct_key.upper() in "ABCD":
        k = correct_key.upper()
        s = re.sub(rf"(?<![A-Za-z0-9])[（(]?\s*{k}\s*[）)]?(?=(?:项|选项|正确|就对|最合理))", "对应选项", s, flags=re.I)
    return re.sub(r"\s{2,}", " ", s).strip()


def generate_quiz_question_hint(
    db: Any,
    username: str,
    *,
    question_id: str,
    question_num: int = 1,
    lesson_id: int | None = None,
    stem: str = "",
    choices: list[dict[str, Any]] | None = None,
    art_style: str = "",
) -> dict[str, Any]:
    """Generate (and cache) a non-spoiler Manga-Style PPT hint card for a single quiz question."""
    from .comic_avatar import resolve_art_style

    ensure_lesson_schema(db)
    qid = str(question_id or "").strip()
    qnum = max(1, int(question_num or 1))
    clean_art_style = (art_style or "").strip()[:80]
    _, style_label = resolve_art_style(clean_art_style)
    if not qid:
        raise ValueError("缺少題目 ID，無法生成提示")

    row = None
    if lesson_id is not None:
        row = db.execute(
            "SELECT id, level, title, quiz_json, hints_json FROM ai_lessons WHERE id = ? AND username = ?",
            (int(lesson_id), username),
        ).fetchone()
    else:
        row = db.execute(
            "SELECT id, level, title, quiz_json, hints_json FROM ai_lessons WHERE username = ? ORDER BY id DESC LIMIT 1",
            (username,),
        ).fetchone()

    resolved_lesson_id: int | None = None
    hints_map: dict[str, Any] = {}
    matched_q: dict[str, Any] | None = None
    lesson_title = "美股基本面与风险管理"
    lv = 1

    if row:
        row_id, row_lv, row_title, quiz_raw, hints_raw = row[0], row[1], row[2], row[3], row[4]
        try:
            parsed_hints = json.loads(hints_raw or "{}")
            if isinstance(parsed_hints, dict):
                hints_map = parsed_hints
        except Exception:  # noqa: BLE001
            hints_map = {}

        quiz_list: list[dict[str, Any]] = []
        if quiz_raw:
            try:
                parsed_q = json.loads(quiz_raw)
                if isinstance(parsed_q, list):
                    quiz_list = parsed_q
            except Exception:  # noqa: BLE001
                quiz_list = []

        for q in quiz_list:
            if isinstance(q, dict) and str(q.get("id") or "") == qid:
                matched_q = q
                break

        if matched_q is not None:
            resolved_lesson_id = int(row_id)
            lv = max(1, min(MAX_LEVEL, int(row_lv or 1)))
            lesson_title = str(row_title or "AI 专属教材").strip()
            cached = hints_map.get(qid)
            if (
                isinstance(cached, dict)
                and isinstance(cached.get("ppt_slide"), dict)
                and (cached.get("art_style") or "") == clean_art_style
            ):
                return {"ok": True, "cached": True, "lesson_id": resolved_lesson_id, "hint": cached}

    if matched_q is not None:
        q_stem = str(matched_q.get("stem") or "").strip()
        q_choices = list(matched_q.get("choices") or [])
        correct_key = str(matched_q.get("answer") or "").strip().upper()
        internal_explain = _strip_answer_spoiler(str(matched_q.get("explain") or ""), correct_key)
    else:
        q_stem = str(stem or "").strip()
        q_choices = [c for c in (choices or []) if isinstance(c, dict)]
        correct_key = ""
        internal_explain = ""

    if not q_stem:
        raise ValueError("缺少題目內容，無法生成提示")

    concept_clue = (
        internal_explain[:54]
        if internal_explain
        else "先看这笔做法是否帮你降低单一风险，再对照长期复利纪律。"
    )
    fallback_slide = {
        "deck_tag": f"小测第 {qnum} 题 · AI 提示 PPT",
        "slide_title": f"第 {qnum} 题破题思路：回归长期风险管理",
        "metric_left": {"label": "常见易错陷阱", "value": "极端满仓或盲目跟风"},
        "metric_right": {"label": "破题核心原则", "value": "风险分散与长期纪律"},
        "bullets": [
            _strip_answer_spoiler(f"核心原理：{concept_clue}", correct_key),
            "排除法线索：凡是「全仓孤注一掷」「永不亏损」或「不看仓位/基本面」的绝对化表述，通常都违背长期风控。",
            "自我检验反问：如果市场突发黑天鹅回调 20%，你选的做法能否保住本金并继续留在市场？",
        ],
    }
    fallback_bubbles = normalize_page_bubbles(
        [
            {"speaker": "mentor", "text": f"第 {qnum} 题先别急着选！"},
            {"speaker": "mentor", "text": "用排除法看哪项最稳健。"},
        ],
        default_speaker="mentor",
    )
    hint_obj: dict[str, Any] = {
        "question_id": qid,
        "question_num": qnum,
        "mode": "ppt",
        "location": "导师研讨室",
        "title": f"第 {qnum} 题・AI 解题锦囊",
        "bubbles": fallback_bubbles,
        "dialogue": " ".join(b["text"] for b in fallback_bubbles),
        "caption": f"理财导师在研讨室投影幕前圈出第 {qnum} 题的核心概念，引导你用排除法找出兼顾分散与长期纪律的答案。",
        "key_point": "避开「满仓梭哈、永不亏损、凭情绪操作」等极端陷阱，紧扣长期风险控制。",
        "visual_prompt": "young female finance mentor in sunlit seminar room pointing gently at glowing holographic PPT chart on projector screen, warm encouraging smile",
        "ppt_slide": fallback_slide,
        "art_style": clean_art_style,
        "image_url": "",
        "source": "pending",
    }

    from .ai_agent import get_deepseek_config
    cfg = get_deepseek_config()
    if cfg["enabled"]:
        choices_text = "\n".join(
            f"{str(c.get('key') or '').strip()}. {str(c.get('text') or '').strip()}"
            for c in q_choices[:6]
            if isinstance(c, dict)
        )
        llm_user = json.dumps(
            {
                "lesson_title": lesson_title,
                "level": lv,
                "question_num": qnum,
                "stem": q_stem,
                "choices": choices_text,
                "background_concept_clue": internal_explain,
            },
            ensure_ascii=False,
        )
        llm_sys = (
            f"你是【{style_label}】漫画风格的大学女理财导师，在研讨室投影屏前用【一页漫画风格 PPT】给正在做小测的学生提供解题提示。"
            "全程使用标准普通话（简体中文，不要粤语）。\n"
            "【防剧透铁律（极其重要）】：\n"
            "1. 绝对禁止直接说出正确选项字母（严禁出现“选A/B/C/D”“答案是…”“某项正确”），也不要逐字照抄正确选项原文！\n"
            "2. 只点拨这道题背后的金融原理、对比常见误区，并给出 1 条清晰的排除法思考线索与 1 个自我检验反问，让学生自己选出答案。\n"
            "3. bubbles 对话气泡只能放 2 个超短纯口语短句（每句 6~16 字，严禁括号动作描写或说话人前缀）。\n"
            "严格输出纯 JSON（不要代码块）："
            '{"slide_title":"8~18字破题核心概念",'
            '"bubbles":[{"speaker":"mentor","text":"6~15字亲切点拨短句"},{"speaker":"mentor","text":"6~15字启发思考短句"}],'
            '"caption":"18~36字研讨室导师指着PPT点拨的场景描写",'
            '"key_point":"14~26字破题口诀",'
            '"visual_prompt":"short English comic scene of young female finance mentor pointing at glowing PPT slide on projector screen with distinct gesture",'
            '"metric_left":{"label":"常见直觉误区","value":"6~14字误区概括"},'
            '"metric_right":{"label":"正确思考锚点","value":"6~14字核心原则"},'
            '"bullets":["原理提示：…","排除法线索：…","自我检验反问：…"]}'
        )
        try:
            r = requests.post(
                f"{cfg['base_url']}/chat/completions",
                headers={"Authorization": f"Bearer {cfg['api_key']}", "Content-Type": "application/json"},
                json={
                    "model": cfg["model"],
                    "messages": [{"role": "system", "content": llm_sys}, {"role": "user", "content": llm_user}],
                    "response_format": {"type": "json_object"},
                    "temperature": 0.55,
                    "max_tokens": 900,
                },
                timeout=22,
            )
            if r.status_code == 200:
                raw = ((r.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                parsed = _extract_json_obj(raw)
                if isinstance(parsed, dict):
                    raw_bubbles = parsed.get("bubbles")
                    if isinstance(raw_bubbles, list):
                        for rb in raw_bubbles:
                            if isinstance(rb, dict) and rb.get("text"):
                                rb["text"] = _strip_answer_spoiler(str(rb["text"]), correct_key)
                                rb["speaker"] = "mentor"
                    norm_bubbles = normalize_page_bubbles(raw_bubbles, default_speaker="mentor")
                    for b in norm_bubbles:
                        b["text"] = _strip_answer_spoiler(b["text"], correct_key)

                    slide_input = {
                        "deck_tag": fallback_slide["deck_tag"],
                        "slide_title": _strip_answer_spoiler(str(parsed.get("slide_title") or ""), correct_key),
                        "metric_left": parsed.get("metric_left"),
                        "metric_right": parsed.get("metric_right"),
                        "bullets": [
                            _strip_answer_spoiler(str(b or ""), correct_key)
                            for b in (parsed.get("bullets") or [])
                            if str(b or "").strip()
                        ],
                    }
                    norm_slide = _normalize_ppt_slide(
                        slide_input,
                        fallback_slide=fallback_slide,
                        title=fallback_slide["slide_title"],
                    )
                    norm_slide["slide_title"] = _strip_answer_spoiler(norm_slide.get("slide_title") or "", correct_key)
                    norm_slide["bullets"] = [
                        _strip_answer_spoiler(b, correct_key)
                        for b in (norm_slide.get("bullets") or [])
                    ]
                    cap = _strip_answer_spoiler(str(parsed.get("caption") or hint_obj["caption"]), correct_key)[:170]
                    kp = _strip_answer_spoiler(str(parsed.get("key_point") or hint_obj["key_point"]), correct_key)[:95]
                    vis = str(parsed.get("visual_prompt") or hint_obj["visual_prompt"]).strip()[:240]
                    hint_obj.update({
                        "bubbles": norm_bubbles,
                        "dialogue": " ".join(b["text"] for b in norm_bubbles)[:120],
                        "caption": cap or hint_obj["caption"],
                        "key_point": kp or hint_obj["key_point"],
                        "visual_prompt": vis or hint_obj["visual_prompt"],
                        "ppt_slide": norm_slide,
                    })
        except Exception as exc:  # noqa: BLE001
            log.warning("Quiz hint LLM generation fallback: %s", exc)

    hint_obj.pop("answer", None)
    if resolved_lesson_id is not None:
        hints_map[qid] = hint_obj
        db.execute(
            "UPDATE ai_lessons SET hints_json = ? WHERE id = ? AND username = ?",
            (json.dumps(hints_map, ensure_ascii=False), resolved_lesson_id, username),
        )
    return {
        "ok": True,
        "cached": False,
        "lesson_id": resolved_lesson_id,
        "hint": hint_obj,
    }


def attach_quiz_hint_image(
    db: Any,
    username: str,
    lesson_id: int,
    question_id: str,
    image_url: str,
) -> bool:
    """Persist a lazily-rendered Manga-PPT hint artwork URL inside `ai_lessons.hints_json`."""
    if not image_url or not question_id:
        return False
    ensure_lesson_schema(db)
    row = db.execute(
        "SELECT hints_json FROM ai_lessons WHERE id = ? AND username = ?",
        (int(lesson_id), username),
    ).fetchone()
    if not row:
        return False
    try:
        hints_map = json.loads(row[0] or "{}")
    except Exception:  # noqa: BLE001
        return False
    qid = str(question_id)
    if not isinstance(hints_map, dict) or not isinstance(hints_map.get(qid), dict):
        return False
    hints_map[qid]["image_url"] = image_url
    hints_map[qid]["source"] = "live-ai"
    db.execute(
        "UPDATE ai_lessons SET hints_json = ? WHERE id = ? AND username = ?",
        (json.dumps(hints_map, ensure_ascii=False), int(lesson_id), username),
    )
    return True


def refresh_user_recommendations(engine: Any, username: str) -> dict[str, Any]:
    """Generate a fresh set of 3 stock recommendations tailored to current holdings."""
    pf = engine.portfolio(username)
    lesson = get_latest_lesson(engine.db, username)
    level = lesson["level"] if lesson else 1
    lesson_id = lesson["id"] if lesson else None
    summary, items = _llm_recommendations(pf.get("positions") or [], pf.get("total") or {}, level=level)
    save_recommendations(
        engine.db,
        username,
        pf.get("positions") or [],
        summary,
        items,
        lesson_id=lesson_id,
        level=level,
    )
    return get_hydrated_recommendations(engine, username)


def get_hydrated_recommendations(engine: Any, username: str) -> dict[str, Any]:
    """Return current 3 stock picks, Lv.1..3 quiz pass state, and +1% stock boost (capped at $100,000 bought)."""
    db = engine.db
    ensure_lesson_schema(db)
    pf = engine.portfolio(username)
    positions = pf.get("positions") or []
    qmap = _qty_map(positions)
    lesson = get_latest_lesson(db, username)
    prog = get_user_progress(db, username)

    row = db.execute(
        "SELECT lesson_id, level, recs_json, updated_at FROM ai_recommendations WHERE username = ?",
        (username,),
    ).fetchone()

    stored: dict[str, Any] | None = None
    if row:
        try:
            stored = json.loads(row[2])
        except Exception:
            stored = None

    if not stored or not isinstance(stored.get("items"), list) or len(stored["items"]) < 3:
        summary, fb_items = _fallback_recommendations(positions)
        stored = save_recommendations(
            db,
            username,
            positions,
            summary,
            fb_items,
            lesson_id=lesson["id"] if lesson else None,
            level=prog["current_level"],
        )
        level = prog["current_level"]
        updated_at = datetime.now(timezone.utc).isoformat()
    else:
        level = prog["current_level"]
        updated_at = row[3]

    created_epoch = float(stored.get("created_epoch") or 0.0)
    u = engine._user(username)

    order_rows = db.execute(
        "SELECT symbol, status, created_at FROM orders "
        "WHERE user_id = ? AND side = 'BUY' AND status IN ('FILLED', 'PENDING') "
        "ORDER BY id DESC LIMIT 60",
        (u["id"],),
    ).fetchall()
    order_status_by_sym: dict[str, str] = {}
    for orow in order_rows:
        osym = str(orow[0] or "").upper()
        ostatus = str(orow[1] or "").upper()
        ots = float(orow[2] or 0.0)
        if ots >= created_epoch - 1.0:
            prev_st = order_status_by_sym.get(osym)
            if ostatus == "FILLED" or prev_st is None:
                order_status_by_sym[osym] = ostatus

    trade_rows = db.execute(
        "SELECT symbol, COALESCE(SUM(qty), 0), COALESCE(SUM(amount), 0) FROM trades "
        "WHERE user_id = ? AND side = 'BUY' AND executed_at >= ? GROUP BY symbol",
        (u["id"], created_epoch - 1.0),
    ).fetchall()
    filled_by_sym: dict[str, tuple[int, float]] = {}
    for tr in trade_rows:
        tsym = str(tr[0] or "").upper()
        filled_by_sym[tsym] = (int(tr[1] or 0), float(tr[2] or 0.0))

    hydrated_items: list[dict[str, Any]] = []
    bought_symbols: list[str] = []
    total_filled_buy_usd = 0.0
    for raw_it in stored["items"][:3]:
        sym = str(raw_it.get("symbol") or "").upper()
        baseline_qty = int(raw_it.get("baseline_qty") or 0)
        current_qty = int(qmap.get(sym, 0))
        ord_st = order_status_by_sym.get(sym)

        bought_status: str | None = None
        if current_qty > baseline_qty or ord_st == "FILLED":
            bought_status = "FILLED"
        elif ord_st == "PENDING":
            bought_status = "PENDING"
        bought = bought_status is not None
        if bought:
            bought_symbols.append(sym)

        t_qty, t_amt = filled_by_sym.get(sym, (0, 0.0))
        added_qty = max(0, current_qty - baseline_qty)
        if t_qty > 0 and added_qty > 0:
            eff_qty = min(t_qty, added_qty)
            sym_filled_usd = round(t_amt * (eff_qty / t_qty), 2)
        else:
            sym_filled_usd = 0.0
        total_filled_buy_usd += sym_filled_usd

        price: float | None = None
        try:
            q = engine._quote(sym)
            price = round(float(q.price), 2)
        except Exception:
            price = None

        hydrated_items.append({
            "symbol": sym,
            "name": raw_it.get("name") or (_UNIVERSE_MAP.get(sym, {}).get("name_zh") or sym),
            "sector": raw_it.get("sector") or "美股精选",
            "reason": raw_it.get("reason") or "",
            "price": price,
            "baseline_qty": baseline_qty,
            "current_qty": current_qty,
            "bought": bought,
            "bought_status": bought_status,
            "filled_buy_usd": sym_filled_usd,
        })

    lv1_ok = bool(prog["lv1_passed"])
    lv2_ok = bool(prog["lv2_passed"])
    lv3_ok = bool(prog["lv3_passed"])
    quiz_passed = lv3_ok
    quiz_score = int(lv1_ok) + int(lv2_ok) + int(lv3_ok)
    quiz_total = MAX_LEVEL
    quiz_source = "ai"

    boost_key = "ai-lv3-stock-boost"
    boost_row = db.execute(
        "SELECT amount FROM curriculum_boosts WHERE user_id = ? AND week_id = ?",
        (u["id"], boost_key),
    ).fetchone()
    boost_claimed = bool(boost_row)
    claimed_amount = round(float(boost_row[0]), 2) if boost_row else 0.0

    total_filled_buy_usd = round(total_filled_buy_usd, 2)
    eligible_buy_usd = round(min(total_filled_buy_usd, MAX_BOOST_BUY_USD), 2)
    estimated_boost_usd = round(eligible_buy_usd * STOCK_RETURN_BOOST_PCT, 2)

    completed_buy = len(bought_symbols) >= 1
    can_boost = bool(lv3_ok and eligible_buy_usd > 0 and not boost_claimed)

    return {
        "round_id": stored.get("round_id") or "",
        "level": level,
        "current_level": level,
        "boost_level": MAX_LEVEL,
        "portfolio_summary": stored.get("portfolio_summary") or "",
        "items": hydrated_items,
        "bought_symbols": bought_symbols,
        "completed_buy": completed_buy,
        "filled_buy_usd": total_filled_buy_usd,
        "eligible_buy_usd": eligible_buy_usd,
        "max_boost_buy_usd": MAX_BOOST_BUY_USD,
        "estimated_boost_usd": estimated_boost_usd,
        "quiz_passed": quiz_passed,
        "lv3_passed": lv3_ok,
        "level_passed": {"1": lv1_ok, "2": lv2_ok, "3": lv3_ok},
        "quiz_score": quiz_score,
        "quiz_total": quiz_total,
        "quiz_source": quiz_source,
        "boost_claimed": boost_claimed,
        "claimed_amount": claimed_amount,
        "can_boost": can_boost,
        "updated_at": updated_at,
    }


def claim_ai_recommendation_boost(engine: Any, username: str) -> dict[str, Any]:
    """Credit +1% bonus on eligible bought AI-recommended stock amount (capped at USD 100,000 -> max USD 1,000)
    ONLY after passing Lv.3 quiz, then refresh the next round of 3 recommendations."""
    recs = get_hydrated_recommendations(engine, username)
    if recs["boost_claimed"]:
        raise CurriculumError("已領取過推薦股票 +1% 收益加成（每帳戶限領一次）")
    if not recs["lv3_passed"]:
        raise CurriculumError("需先依序答對 Lv.1 → Lv.2 → Lv.3 的題目（完成 Level 3）才可領取加成")
    if recs["eligible_buy_usd"] <= 0:
        if recs["completed_buy"]:
            raise CurriculumError("推薦股買單尚在排隊待成交，成交後即可按買入額（上限 USD 100,000）領取 +1% 加成")
        raise CurriculumError("請先從 3 隻推薦股票中買入並持有至少 1 隻")

    eligible_usd = round(min(float(recs["eligible_buy_usd"]), MAX_BOOST_BUY_USD), 2)
    amount = round(eligible_usd * STOCK_RETURN_BOOST_PCT, 2)
    if amount <= 0:
        raise CurriculumError("買入金額太小，無法計算 1% 加成")

    boost_key = "ai-lv3-stock-boost"
    u = engine._user(username)
    now = time.time()

    with engine.lock:
        with engine._tx() as db:
            exists = db.execute(
                "SELECT 1 FROM curriculum_boosts WHERE user_id = ? AND week_id = ?",
                (u["id"], boost_key),
            ).fetchone()
            if exists:
                raise CurriculumError("已領取過推薦股票 +1% 收益加成（每帳戶限領一次）")
            cash = db.execute(
                "SELECT balance FROM cash WHERE user_id = ? AND currency = 'USD'",
                (u["id"],),
            ).fetchone()
            if not cash:
                raise CurriculumError("搵唔到 USD 現金戶口")
            db.execute(
                "UPDATE cash SET balance = ROUND(balance + ?, 2) WHERE user_id = ? AND currency = 'USD'",
                (amount, u["id"]),
            )
            db.execute(
                "INSERT INTO curriculum_boosts(user_id, week_id, amount, equity_at_credit, credited_at) "
                "VALUES (?,?,?,?,?)",
                (u["id"], boost_key, amount, eligible_usd, now),
            )

    next_recs = refresh_user_recommendations(engine, username)
    return {
        "ok": True,
        "credited": True,
        "amount": amount,
        "eligible_buy_usd": eligible_usd,
        "max_boost_buy_usd": MAX_BOOST_BUY_USD,
        "level": MAX_LEVEL,
        "recommendations": next_recs,
    }
