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

QUIZ_TOTAL = 5
QUIZ_PASS_SCORE = 4

LEVELS = [
    {"level": 1, "name": "入门", "topic": "认识股票与账户"},
    {"level": 2, "name": "基础", "topic": "仓位与分散配置"},
    {"level": 3, "name": "进阶", "topic": "基本面与估值"},
    {"level": 4, "name": "中高阶", "topic": "风险管理与组合优化"},
    {"level": 5, "name": "高阶", "topic": "策略体系与宏观视野"},
]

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
        "quiz_json TEXT, quiz_attempt_json TEXT, pages_json TEXT)"
    )
    cols = {r[1] for r in db.execute("PRAGMA table_info(ai_lessons)").fetchall()}
    if "quiz_json" not in cols:
        db.execute("ALTER TABLE ai_lessons ADD COLUMN quiz_json TEXT")
    if "quiz_attempt_json" not in cols:
        db.execute("ALTER TABLE ai_lessons ADD COLUMN quiz_attempt_json TEXT")
    if "pages_json" not in cols:
        db.execute("ALTER TABLE ai_lessons ADD COLUMN pages_json TEXT")
    db.execute("CREATE INDEX IF NOT EXISTS idx_ai_lessons_user ON ai_lessons(username, id)")

    db.execute(
        "CREATE TABLE IF NOT EXISTS ai_comics ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL, title TEXT NOT NULL, "
        "lesson_tip TEXT, panels_json TEXT NOT NULL, created_at TEXT NOT NULL)"
    )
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
    info = LEVELS[max(1, min(5, level)) - 1]
    comic_tip = str(comic.get("lesson") or "").strip() or f"围绕本级「{info['topic']}」，注重仓位控制与跨行业分散"

    raw = [
        {
            "stem": f"结合你刚学习的 Lv.{level}（{info['name']}）教材，关于「{comic_tip[:36]}」，以下哪项做法最合理？",
            "choices": [
                {"key": "A", "text": "把全部资金压在涨得最快的一只热门股票上"},
                {"key": "B", "text": "控制单只个股仓位并跨行业或搭配宽基 ETF 分散配置"},
                {"key": "C", "text": "完全不看持仓占比，涨跌全凭心情追买"},
                {"key": "D", "text": "只要股票名字不同，哪怕全在同一行业也算充分分散"},
            ],
            "answer": "B",
            "explain": "真正的分散配置需要跨行业与跨资产类别，单一赛道的股票容易同涨同跌。",
        },
        {
            "stem": f"假设你目前持有 {main_sym}，若想降低单一公司突发利空带来的回撤冲击，单只个股仓位一般建议控制在总资产的什么范围？",
            "choices": [
                {"key": "A", "text": "80%～100%，集中才能暴富"},
                {"key": "B", "text": "15%～30% 以内，搭配核心底仓和现金缓冲"},
                {"key": "C", "text": "必须正好 50%，其余全部空仓"},
                {"key": "D", "text": "仓位比例对总资产波动没有任何影响"},
            ],
            "answer": "B",
            "explain": "把单只个股控制在总权益 15%～30% 之内，可以在享受增长的同时防止单票黑天鹅重创账户。",
        },
        {
            "stem": "为什么课程建议在组合中加入像 SPY 或 QQQ 这类宽基 ETF 作为核心底仓？",
            "choices": [
                {"key": "A", "text": "因为 ETF 保证每天上涨、永远不会亏损"},
                {"key": "B", "text": "因为一篮子成分股自动分散了个别公司经营风险"},
                {"key": "C", "text": "因为买入 ETF 后就再也不需要复盘账户"},
                {"key": "D", "text": "因为 ETF 的价格永远固定不变"},
            ],
            "answer": "B",
            "explain": "宽基 ETF 跟踪整个指数的一篮子企业，能显著平滑个股的非系统性风险（但仍有市场波动）。",
        },
        {
            "stem": "在美股模拟账户中下单买入推荐股票前，以下哪一项最符合纪律化交易习惯？",
            "choices": [
                {"key": "A", "text": "写下简短的买入理由，确认它与现有持仓形成互补且资金留有余地"},
                {"key": "B", "text": "看到别人买什么就立刻全仓跟买，不需要任何理由"},
                {"key": "C", "text": "只要股价跌了一天就马上盲目加倍抄底"},
                {"key": "D", "text": "从不检查账户现金余额与仓位比例"},
            ],
            "answer": "A",
            "explain": "记录买入理由并核对仓位与现金缓冲，能帮助你避免情绪化追高杀跌，也方便后续复盘。",
        },
        {
            "stem": "如果组合里的股票全部集中在高波动科技成长板块，当科技板块整体回调时通常会发生什么？",
            "choices": [
                {"key": "A", "text": "几只股票互相完全对冲，账户净值纹丝不动"},
                {"key": "B", "text": "多只持仓容易同步下跌，导致账户整体回撤放大"},
                {"key": "C", "text": "所有股票会自动转化为美元现金"},
                {"key": "D", "text": "持仓股数会随着下跌自动翻倍"},
            ],
            "answer": "B",
            "explain": "同一板块股票具有高度相关性，市场风格切换时往往同步回撤，因此需要跨行业配置。",
        },
    ]
    return [
        {
            "id": f"ai_q{idx + 1}",
            "stem": item["stem"],
            "choices": item["choices"],
            "answer": item["answer"],
            "explain": item["explain"],
        }
        for idx, item in enumerate(raw)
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
            "stem": q["stem"],
            "choices": q["choices"],
            "answer": q["answer"],
            "explain": q["explain"],
        }
        for idx, q in enumerate(cleaned[:QUIZ_TOTAL])
    ]


def public_ai_quiz(quiz_list: list[dict[str, Any]], attempt: dict[str, Any] | None, lesson_id: int) -> dict[str, Any]:
    """Strip answer keys & explanations before sending AI quiz to clients."""
    return {
        "lesson_id": lesson_id,
        "total": len(quiz_list),
        "passScore": QUIZ_PASS_SCORE,
        "questions": [
            {"id": q["id"], "stem": q["stem"], "choices": q["choices"]}
            for q in quiz_list
        ],
        "attempt": attempt,
    }


_CN_STEPS = ("第一步", "第二步", "第三步", "第四步", "第五步", "第六步")


def _fallback_lesson_pages(level: int, comic: dict[str, Any] | None, story: dict[str, Any] | None) -> list[dict[str, Any]]:
    story = story or {}
    comic = comic or {}
    lv = max(1, min(5, int(level)))
    info = LEVELS[lv - 1]
    positions = story.get("positions") or []
    syms = "、".join(str(p.get("symbol")) for p in positions[:5] if p.get("symbol")) or "暂未持仓"
    comic_title = str(comic.get("title") or "投资实战课堂").strip()
    comic_tip = str(comic.get("lesson") or "").strip() or "避免仓位过度集中，学会跨行业均衡配置"
    equity = (story.get("total") or {}).get("equity")
    eq_txt = f"{float(equity):,.0f}" if equity is not None else "1,000,000"

    raw_pages = [
        {
            "title": "第一步：回顾漫画重点与账户体检",
            "dialogue": f"刚才在《{comic_title[:16]}》里，老师指出核心问题就是：{comic_tip[:30]}。",
            "caption": f"你的模拟账户当前总净值约 {eq_txt} 美元，持仓包括：{syms}。先把账户全景看清楚。",
            "key_point": "复盘第一步不是盯涨跌，而是看清自己持有什么、风险集中在哪。",
            "visual_prompt": "university student holding glowing tablet showing portfolio dashboard in sunlit classroom, young female financial mentor pointing warmly at tablet",
        },
        {
            "title": f"第二步：认识 Lv.{lv} 核心主题——{info['topic']}",
            "dialogue": f"今天这节 Lv.{lv} {info['name']}课，我们聚焦「{info['topic']}」，一步一步拆解！",
            "caption": f"围绕「{info['topic']}」，理财老师在黑板列出最关键的判断思路，帮你建立清晰投资框架。",
            "key_point": f"先搞懂买每只股票的逻辑，再决定买多少，做到心里有数。",
            "visual_prompt": "energetic young female financial mentor writing clear framework steps on green classroom chalkboard with sunbeams streaming through windows",
        },
        {
            "title": "第三步：算清你的仓位与行业相关性",
            "dialogue": "算算看：单一持股如果超过总资产三成，一次大跌就会让你很难受哦！",
            "caption": f"检视当前持仓（{syms}）：同板块股票往往同涨同跌，建议把单只股票控制在 15%~30% 以内。",
            "key_point": "单只股票仓位建议不超过 15%~30%，避免同一赛道风险重复叠加。",
            "visual_prompt": "mentor standing beside classroom projector showing sector pie chart and risk meter, student leaning forward taking notes",
        },
        {
            "title": "第四步：用宽基 ETF 与跨行业龙头打底",
            "dialogue": "试试用 SPY、QQQ 做稳健底仓，再搭配医疗、金融或必需消费龙头分散风险！",
            "caption": "宽基 ETF 自带一篮子行业分散效果，搭配不同景气周期的企业，能显著平滑净值回撤。",
            "key_point": "分散不是换股票名字，而是跨行业、跨资产类别配置。",
            "visual_prompt": "mentor smiling explaining diversification diagram on illuminated whiteboard overlooking clouds outside large university window",
        },
        {
            "title": "第五步：动手练习与本级升级条件",
            "dialogue": "课后先做 5 题「小测」，再去「推荐／加成」从 3 只股票里挑 1 只试试优化组合吧！",
            "caption": "通过本课小测（≥4/5）并在「推荐／加成」买入 1 只推荐美股，即可领取 1% 资金加成并解锁下一轮进阶。",
            "key_point": "学练结合：小测及格 + 3 选 1 实战买入，才算真正掌握本级内容。",
            "visual_prompt": "golden hour sunset light flooding classroom, mentor giving encouraging thumbs up while university student smiles confidently with notebook",
        },
    ]
    return [
        {
            "page": i + 1,
            "title": p["title"],
            "dialogue": p["dialogue"],
            "caption": p["caption"],
            "key_point": p["key_point"],
            "visual_prompt": p["visual_prompt"],
            "image_url": "",
            "source": "pending",
        }
        for i, p in enumerate(raw_pages)
    ]


def _normalize_lesson_pages(raw_pages: Any, level: int, comic: dict[str, Any] | None, story: dict[str, Any] | None) -> list[dict[str, Any]]:
    fallback = _fallback_lesson_pages(level, comic, story)
    cleaned: list[dict[str, Any]] = []
    if isinstance(raw_pages, list):
        for idx, p in enumerate(raw_pages[:6]):
            if not isinstance(p, dict):
                continue
            title = str(p.get("title") or "").strip()
            dialogue = str(p.get("dialogue") or "").strip()
            caption = str(p.get("caption") or "").strip()
            key_point = str(p.get("key_point") or p.get("point") or "").strip()
            visual = str(p.get("visual_prompt") or "").strip()
            if not (dialogue or caption):
                continue
            step_prefix = _CN_STEPS[min(len(cleaned), len(_CN_STEPS) - 1)]
            if not title:
                title = f"{step_prefix}：核心解析"
            elif step_prefix not in title and not title.startswith("第"):
                title = f"{step_prefix}：{title}"
            cleaned.append({
                "page": len(cleaned) + 1,
                "title": title[:40],
                "dialogue": (dialogue or caption)[:120],
                "caption": (caption or dialogue)[:160],
                "key_point": (key_point or caption or dialogue)[:90],
                "visual_prompt": (visual or f"Makoto Shinkai classroom scene teaching step {len(cleaned) + 1}: {title}")[:220],
                "image_url": str(p.get("image_url") or ""),
                "source": str(p.get("source") or "pending"),
            })
    if len(cleaned) < 3:
        return fallback
    return cleaned


def _pages_to_markdown(title: str, comic_title: str, pages: list[dict[str, Any]]) -> str:
    lines = [f"# {title}", ""]
    if comic_title:
        lines.append(f"> 本课根据你观看的漫画《{comic_title}》生成。")
        lines.append("")
    for p in pages:
        lines.append(f"## {p['title']}")
        lines.append("")
        if p.get("dialogue"):
            lines.append(f"💬 **老师讲解**：「{p['dialogue']}」")
            lines.append("")
        if p.get("caption"):
            lines.append(p["caption"])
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


def _row_to_lesson_dict(row: Any, db: Any | None = None) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any] | None]:
    row_id, level_raw, title, markdown, comic_title, created_at, quiz_raw, attempt_raw = (
        row[0], row[1], row[2], row[3], row[4], row[5], row[6], row[7]
    )
    pages_raw = row[8] if len(row) > 8 else None
    lv = max(1, min(5, int(level_raw)))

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
        "markdown": markdown,
        "pages": pages,
        "comic_title": comic_title or "",
        "created_at": created_at,
        "quiz": public_ai_quiz(quiz_list, attempt, row_id),
    }
    return lesson_dict, quiz_list, attempt


def get_latest_lesson(db: Any, username: str) -> dict[str, Any] | None:
    ensure_lesson_schema(db)
    row = db.execute(
        "SELECT id, level, title, markdown, comic_title, created_at, quiz_json, quiz_attempt_json, pages_json "
        "FROM ai_lessons WHERE username = ? ORDER BY id DESC LIMIT 1",
        (username,),
    ).fetchone()
    if not row:
        return None
    lesson_dict, _, _ = _row_to_lesson_dict(row, db=db)
    return lesson_dict


def _get_raw_quiz(db: Any, username: str, lesson_id: int | None = None) -> tuple[int, list[dict[str, Any]], dict[str, Any] | None] | None:
    ensure_lesson_schema(db)
    if lesson_id is not None:
        row = db.execute(
            "SELECT id, level, title, markdown, comic_title, created_at, quiz_json, quiz_attempt_json, pages_json "
            "FROM ai_lessons WHERE username = ? AND id = ?",
            (username, int(lesson_id)),
        ).fetchone()
    else:
        row = db.execute(
            "SELECT id, level, title, markdown, comic_title, created_at, quiz_json, quiz_attempt_json, pages_json "
            "FROM ai_lessons WHERE username = ? ORDER BY id DESC LIMIT 1",
            (username,),
        ).fetchone()
    if not row:
        return None
    lesson_dict, quiz_list, attempt = _row_to_lesson_dict(row, db=db)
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
) -> int:
    ensure_lesson_schema(db)
    now = datetime.now(timezone.utc).isoformat()
    # Keep previous lessons so users can revisit past manga textbooks in 生成記錄
    cur = db.execute(
        "INSERT INTO ai_lessons(username, level, title, markdown, comic_title, created_at, quiz_json, quiz_attempt_json, pages_json) "
        "VALUES (?,?,?,?,?,?,?,NULL,?)",
        (
            username,
            level,
            title,
            markdown,
            comic_title,
            now,
            json.dumps(quiz_list, ensure_ascii=False),
            json.dumps(pages, ensure_ascii=False),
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
        "INSERT INTO ai_comics(username, title, lesson_tip, panels_json, created_at) VALUES (?,?,?,?,?)",
        (
            username,
            str(comic.get("title") or "我的投資實戰課堂漫畫")[:120],
            str(comic.get("lesson") or "")[:300],
            json.dumps(panels, ensure_ascii=False),
            now,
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
        lv = max(1, min(5, int(lv_raw)))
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
            "SELECT id, title, lesson_tip, panels_json, created_at FROM ai_comics WHERE id = ? AND username = ?",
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
        }
    if kind == "lesson":
        row = db.execute(
            "SELECT id, level, title, markdown, comic_title, created_at, quiz_json, quiz_attempt_json, pages_json "
            "FROM ai_lessons WHERE id = ? AND username = ?",
            (int(item_id), username),
        ).fetchone()
        if not row:
            return None
        lesson_dict, _, _ = _row_to_lesson_dict(row, db=db)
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
    """Heuristic starting level when the LLM is unavailable; never jumps more than +1."""
    if prev_level is None:
        n_trades = len(story.get("recent_trades") or [])
        n_pos = len(story.get("positions") or [])
        return 1 if n_trades == 0 else (2 if n_pos >= 1 else 1)
    return max(1, min(5, prev_level + 1))


def _fallback_lesson(level: int, comic: dict[str, Any], story: dict[str, Any]) -> tuple[str, str]:
    info = LEVELS[level - 1]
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
        "## 第四步：动手练习\n\n1. 先完成本课「小测」巩固知识点。\n"
        "2. 到「推荐／加成」页，从 AI 根据你持仓推荐的 3 只股票中选买 1 只优化组合。\n"
        "3. 完成后即可领取本级 1% 资金加成并解锁下一轮推荐。\n\n"
        "## 小结\n\n掌握本级内容后，再生成一次漫画，AI 会根据你的新表现带你进入下一级。\n"
    )
    return title, md


def _llm_lesson(
    level_hint: int,
    prev_level: int | None,
    comic: dict[str, Any],
    story: dict[str, Any],
) -> tuple[int, str, str, list[dict[str, Any]], list[dict[str, Any]], str, list[dict[str, Any]]] | None:
    from .ai_agent import get_deepseek_config

    cfg = get_deepseek_config()
    if not cfg.get("enabled"):
        return None
    positions = story.get("positions") or []
    held_set = set(_held_symbols(positions))
    candidate_symbols = [u["symbol"] for u in UNIVERSE if u["symbol"] not in held_set][:36]
    levels_desc = "；".join(f"Lv.{l['level']} {l['name']}（{l['topic']}）" for l in LEVELS)
    payload = json.dumps(
        {
            "previous_level": prev_level,
            "suggested_level": level_hint,
            "comic": {
                "title": comic.get("title"),
                "lesson": comic.get("lesson"),
                "pages": [
                    {"title": p.get("title"), "caption": p.get("caption"), "dialogue": p.get("dialogue")}
                    for p in (comic.get("panels") or [])[:8]
                ],
            },
            "total": story.get("total"),
            "positions": positions[:6],
            "held_symbols": sorted(held_set),
            "candidate_symbols_for_recommendations": candidate_symbols,
            "recent_trades": (story.get("recent_trades") or [])[:6],
            "recent_chats": [
                {"role": c.get("role"), "text": str(c.get("text") or "")[:80]}
                for c in (story.get("recent_conversations") or [])[-6:]
            ],
        },
        ensure_ascii=False,
        default=str,
    )
    system = (
        "你是一位耐心的投资理财漫画教材设计师，为模拟美股交易平台的学生编写「漫画教学分镜课本」、配套小测和持仓选股推荐。全程使用标准普通话（简体中文，不要粤语）。\n"
        f"课程共 5 个等级，从初阶到高阶：{levels_desc}。\n"
        "规则：\n"
        "1. 根据用户之前的等级(previous_level)、真实持仓/交易/对话以及刚看完的漫画内容，决定本课等级。"
        "一般与之前相同或升一级；只有用户明显已掌握才升级，绝不跳级；第一次学习时按用户实际水平从 Lv.1 或 Lv.2 开始。\n"
        "2. 用 4～5 页漫画课本分镜(pages)一步一步教用户，标题依次用「第一步：…」「第二步：…」开头，紧扣漫画问题与用户真实股票数字，不要承诺收益。\n"
        "   每页含：title(标题)、dialogue(课堂角色口语讲解，18~45字)、caption(一步步实操教学与真实持仓举例，35~85字)、key_point(一句本页重点)、visual_prompt(简短英文新海诚大学课堂画面描述)。\n"
        "3. 根据本课教学内容编写 5 道单选题(questions)，每题 A/B/C/D 四选一、answer 和 explain。\n"
        "4. 根据用户当前持仓(positions)与资金，从 candidate_symbols_for_recommendations 推荐 3 只未持有的美股(recommendations)，给出中文名、所属行业和针对当前持仓的补强理由；另附一句 portfolio_summary 诊断。\n"
        "严格输出纯 JSON（不要 Markdown 代码块）："
        '{"level":1,"title":"本课标题",'
        '"pages":[{"title":"第一步：看懂持仓与风险","dialogue":"台词","caption":"教学讲解","key_point":"本页重点","visual_prompt":"short English Makoto Shinkai classroom scene"}],'
        '"questions":[{"stem":"题干","choices":[{"key":"A","text":"..."},{"key":"B","text":"..."},{"key":"C","text":"..."},{"key":"D","text":"..."}],"answer":"B","explain":"解析"}],'
        '"portfolio_summary":"一句诊断当前持仓结构的话",'
        '"recommendations":[{"symbol":"SPY","name":"标普500 ETF","sector":"宽基ETF","reason":"针对当前持仓的推荐理由"}]}'
    )
    try:
        r = requests.post(
            f"{cfg['base_url']}/chat/completions",
            headers={"Authorization": f"Bearer {cfg['api_key']}", "Content-Type": "application/json"},
            json={
                "model": cfg["model"],
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": payload}],
                "temperature": 0.55,
                "max_tokens": 3400,
            },
            timeout=55,
        )
        if r.status_code != 200:
            log.warning("AI lesson HTTP %s: %s", r.status_code, (r.text or "")[:200])
            return None
        raw = ((r.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        raw = re.sub(r"<think>[\s\S]*?</think>", "", raw)
        m = re.search(r"\{[\s\S]*\}", raw)
        if not m:
            return None
        data = json.loads(m.group(0))
        lv = int(data.get("level") or level_hint)
        if prev_level is not None:
            lv = max(max(1, prev_level - 1), min(lv, prev_level + 1))
        lv = max(1, min(5, lv))
        title = str(data.get("title") or "").strip() or LEVELS[lv - 1]["topic"]
        pages = _normalize_lesson_pages(data.get("pages"), lv, comic, story)
        raw_md = str(data.get("markdown") or "").strip()
        if len(raw_md) >= 80 and "第一步" in raw_md:
            md = raw_md
        else:
            md = _pages_to_markdown(title, str(comic.get("title") or ""), pages)
        quiz_list = _normalize_quiz(data.get("questions"), lv, comic, story)
        summary, recs = _normalize_recommendations(
            data.get("recommendations"),
            positions,
            raw_summary=str(data.get("portfolio_summary") or ""),
        )
        return lv, title, md, pages, quiz_list, summary, recs
    except Exception as exc:  # noqa: BLE001
        log.warning("AI lesson generation failed: %s", exc)
        return None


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


def generate_lesson_from_comic(db: Any, username: str, comic: dict[str, Any], story: dict[str, Any]) -> dict[str, Any]:
    """Generate + persist a new personalised manga textbook lesson, its 5-question quiz, and 3 stock recommendations."""
    from .comic_avatar import generate_classroom_comic_page

    prev = get_latest_lesson(db, username)
    prev_level = prev["level"] if prev else None
    hint = prev_level if prev_level is not None else _next_level(None, story)
    positions = story.get("positions") or []

    res = _llm_lesson(hint, prev_level, comic, story)
    if res:
        level, title, md, pages, quiz_list, summary, recs = res
    else:
        level = hint
        title, md = _fallback_lesson(level, comic, story)
        pages = _fallback_lesson_pages(level, comic, story)
        quiz_list = _fallback_quiz(level, comic, story)
        summary, recs = _fallback_recommendations(positions)

    # Render page 1 illustration immediately so the manga textbook opens visually without waiting
    if pages and not pages[0].get("image_url"):
        try:
            p1 = generate_classroom_comic_page(pages[0].get("visual_prompt") or pages[0].get("caption") or "", page_num=1)
            if p1 and p1.get("image_url"):
                pages[0]["image_url"] = p1["image_url"]
                pages[0]["source"] = p1.get("source") or "live-ai"
                persist_avatar_token(db, pages[0]["image_url"])
        except Exception as exc:  # noqa: BLE001
            log.warning("Lesson page 1 illustration render failed: %s", exc)

    lesson_id = _save_lesson(db, username, level, title, md, str(comic.get("title") or ""), quiz_list, pages)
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


def schedule_lesson_generation(db: Any, username: str, comic: dict[str, Any], story: dict[str, Any], on_done=None) -> None:
    """Run lesson generation in the background so the comic is not delayed."""
    with _gen_lock:
        if username in _generating:
            return
        _generating.add(username)

    def _run():
        try:
            generate_lesson_from_comic(db, username, comic, story)
            if on_done:
                on_done()
        except Exception as exc:  # noqa: BLE001
            log.warning("Background lesson generation error: %s", exc)
        finally:
            with _gen_lock:
                _generating.discard(username)

    threading.Thread(target=_run, daemon=True).start()


def submit_ai_lesson_quiz(db: Any, username: str, answers: dict[str, Any], lesson_id: int | None = None) -> dict[str, Any]:
    """Grade answers against the user's AI lesson quiz (defaults to latest lesson) and persist the attempt."""
    if not isinstance(answers, dict):
        raise ValueError("answers 必須係物件 {qId: 'A'|...}")
    raw = _get_raw_quiz(db, username, lesson_id=lesson_id)
    if not raw:
        raise ValueError("請先生成專屬教材後再作答")
    lesson_id, quiz_list, _prev = raw
    bank = {q["id"]: q for q in quiz_list}

    cleaned: dict[str, str] = {}
    for k, v in answers.items():
        qid = str(k)
        if qid in bank:
            cleaned[qid] = str(v).strip().upper()
    if len(cleaned) < len(quiz_list):
        raise ValueError(f"仲有 {len(quiz_list) - len(cleaned)} 題未作答")

    score = 0
    details: list[dict[str, Any]] = []
    for q in quiz_list:
        qid = q["id"]
        given = cleaned.get(qid, "")
        correct = str(q.get("answer") or "").upper()
        ok = bool(given) and given == correct
        if ok:
            score += 1
        details.append({
            "id": qid,
            "correct": ok,
            "answer": correct,
            "explain": q.get("explain") or "",
        })

    total = len(quiz_list)
    passed = score >= QUIZ_PASS_SCORE
    now_iso = datetime.now(timezone.utc).isoformat()
    attempt = {
        "lesson_id": lesson_id,
        "score": score,
        "total": total,
        "passScore": QUIZ_PASS_SCORE,
        "passed": passed,
        "answers": cleaned,
        "details": details,
        "submittedAtIso": now_iso,
    }
    db.execute(
        "UPDATE ai_lessons SET quiz_attempt_json = ? WHERE id = ? AND username = ?",
        (json.dumps(attempt, ensure_ascii=False), lesson_id, username),
    )
    return attempt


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
    """Return the user's current 3 stock recommendations hydrated with live prices & buy/quiz/boost status."""
    db = engine.db
    ensure_lesson_schema(db)
    pf = engine.portfolio(username)
    positions = pf.get("positions") or []
    qmap = _qty_map(positions)
    lesson = get_latest_lesson(db, username)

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
            level=lesson["level"] if lesson else 1,
        )
        level = lesson["level"] if lesson else 1
        updated_at = datetime.now(timezone.utc).isoformat()
    else:
        level = lesson["level"] if lesson else int(row[1] or 1)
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

    hydrated_items: list[dict[str, Any]] = []
    bought_symbols: list[str] = []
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
        })

    if lesson and lesson.get("quiz"):
        att = lesson["quiz"].get("attempt")
        quiz_passed = bool(att and att.get("passed"))
        quiz_score = att.get("score") if att else None
        quiz_total = int(lesson["quiz"].get("total") or QUIZ_TOTAL)
        quiz_source = "ai"
    else:
        st = engine.curriculum_user_status(username, CURRENT_WEEK_ID)
        quiz_passed = bool(st.get("mcPassed"))
        quiz_score = st.get("mcScore")
        quiz_total = 7
        quiz_source = "starter"

    boost_level = lesson["level"] if lesson else 0
    boost_key = f"ai-lv-{boost_level}"
    boost_row = db.execute(
        "SELECT 1 FROM curriculum_boosts WHERE user_id = ? AND week_id = ?",
        (u["id"], boost_key),
    ).fetchone()
    boost_claimed = bool(boost_row)

    completed_buy = len(bought_symbols) >= 1
    can_boost = bool(quiz_passed and completed_buy and not boost_claimed)

    return {
        "round_id": stored.get("round_id") or "",
        "level": level,
        "boost_level": boost_level,
        "portfolio_summary": stored.get("portfolio_summary") or "",
        "items": hydrated_items,
        "bought_symbols": bought_symbols,
        "completed_buy": completed_buy,
        "quiz_passed": quiz_passed,
        "quiz_score": quiz_score,
        "quiz_total": quiz_total,
        "quiz_source": quiz_source,
        "boost_claimed": boost_claimed,
        "can_boost": can_boost,
        "updated_at": updated_at,
    }


def claim_ai_recommendation_boost(engine: Any, username: str) -> dict[str, Any]:
    """Credit 1% of total equity in USD cash once per level after quiz pass + buying 1 of 3 recommended stocks,
    then immediately generate the next round of 3 stock recommendations."""
    recs = get_hydrated_recommendations(engine, username)
    if not recs["quiz_passed"]:
        raise CurriculumError("請先完成本課小測並及格")
    if not recs["completed_buy"]:
        raise CurriculumError("請先從 3 隻推薦股票中買入至少 1 隻")
    if recs["boost_claimed"]:
        raise CurriculumError("本等級 1% 資金加成已領取過")

    pf = engine.portfolio(username)
    equity = float((pf.get("total") or {}).get("equity") or 0.0)
    if equity <= 0:
        raise CurriculumError("帳戶總權益無效，無法發放加成")
    amount = round(equity * BOOST_EQUITY_PCT, 2)
    if amount <= 0:
        raise CurriculumError("加成金額太小")

    boost_level = int(recs["boost_level"])
    boost_key = f"ai-lv-{boost_level}"
    u = engine._user(username)
    now = time.time()

    with engine.lock:
        with engine._tx() as db:
            exists = db.execute(
                "SELECT 1 FROM curriculum_boosts WHERE user_id = ? AND week_id = ?",
                (u["id"], boost_key),
            ).fetchone()
            if exists:
                raise CurriculumError("本等級 1% 資金加成已領取過")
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
                (u["id"], boost_key, amount, equity, now),
            )

    next_recs = refresh_user_recommendations(engine, username)
    return {
        "ok": True,
        "credited": True,
        "amount": amount,
        "level": boost_level,
        "recommendations": next_recs,
    }
