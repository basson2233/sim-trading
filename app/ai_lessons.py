"""AI-personalised 5-level curriculum.

After each educational comic is generated, the LLM writes a fresh step-by-step lesson
(Markdown, Standard Mandarin) based on the comic story + the user's real portfolio,
trades and chats. The newest lesson replaces the previous one in the 教材 tab.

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
import threading
from datetime import datetime, timezone
from typing import Any

import requests

log = logging.getLogger("sim-trading")

LEVELS = [
    {"level": 1, "name": "入门", "topic": "认识股票与账户"},
    {"level": 2, "name": "基础", "topic": "仓位与分散配置"},
    {"level": 3, "name": "进阶", "topic": "基本面与估值"},
    {"level": 4, "name": "中高阶", "topic": "风险管理与组合优化"},
    {"level": 5, "name": "高阶", "topic": "策略体系与宏观视野"},
]

_generating: set[str] = set()
_gen_lock = threading.Lock()


def ensure_lesson_schema(db: Any) -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS ai_lessons ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL, level INTEGER NOT NULL, "
        "title TEXT NOT NULL, markdown TEXT NOT NULL, comic_title TEXT, created_at TEXT NOT NULL)"
    )
    db.execute("CREATE INDEX IF NOT EXISTS idx_ai_lessons_user ON ai_lessons(username, id)")


def get_latest_lesson(db: Any, username: str) -> dict[str, Any] | None:
    ensure_lesson_schema(db)
    row = db.execute(
        "SELECT id, level, title, markdown, comic_title, created_at FROM ai_lessons "
        "WHERE username = ? ORDER BY id DESC LIMIT 1",
        (username,),
    ).fetchone()
    if not row:
        return None
    lv = max(1, min(5, int(row[1])))
    return {
        "id": row[0],
        "level": lv,
        "level_name": LEVELS[lv - 1]["name"],
        "level_topic": LEVELS[lv - 1]["topic"],
        "title": row[2],
        "markdown": row[3],
        "comic_title": row[4] or "",
        "created_at": row[5],
    }


def is_generating(username: str) -> bool:
    with _gen_lock:
        return username in _generating


def _save_lesson(db: Any, username: str, level: int, title: str, markdown: str, comic_title: str) -> None:
    ensure_lesson_schema(db)
    now = datetime.now(timezone.utc).isoformat()
    # Replace previous lesson: keep only the newest one per user
    db.execute("DELETE FROM ai_lessons WHERE username = ?", (username,))
    db.execute(
        "INSERT INTO ai_lessons(username, level, title, markdown, comic_title, created_at) VALUES (?,?,?,?,?,?)",
        (username, level, title, markdown, comic_title, now),
    )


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
        "## 第四步：动手练习\n\n1. 打开交易页，检查你最大的一笔持仓占比。\n"
        "2. 如果超过 30%，尝试分批减仓或加入一只不同行业的股票。\n"
        "3. 在 AI 顾问对话中说说你的调整理由。\n\n"
        "## 小结\n\n掌握本级内容后，再生成一次漫画，AI 会根据你的新表现带你进入下一级。\n"
    )
    return title, md


def _llm_lesson(level_hint: int, prev_level: int | None, comic: dict[str, Any], story: dict[str, Any]) -> tuple[int, str, str] | None:
    from .ai_agent import get_deepseek_config

    cfg = get_deepseek_config()
    if not cfg.get("enabled"):
        return None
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
            "positions": (story.get("positions") or [])[:6],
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
        "你是一位耐心的投资理财课程设计师，为模拟美股交易平台的学生编写个性化教材。全程使用标准普通话（简体中文，不要粤语）。\n"
        f"课程共 5 个等级，从初阶到高阶：{levels_desc}。\n"
        "规则：\n"
        "1. 根据用户之前的等级(previous_level)、真实持仓/交易/对话以及刚看完的漫画内容，决定本课等级。"
        "一般与之前相同或升一级；只有用户明显已掌握才升级，绝不跳级；第一次学习时按用户实际水平从 Lv.1 或 Lv.2 开始。\n"
        "2. 教材必须紧扣漫画里老师指出的问题，并引用用户真实的股票代码和数字。\n"
        "3. 一步一步教：用「第一步、第二步……」组织 4～6 个步骤，每步讲一个概念 + 结合用户组合的例子；"
        "最后有「动手练习」（2～3 个可在平台上完成的任务）和「升级条件」（说明要掌握什么才能进入下一级）。\n"
        "4. 用 Markdown：# 标题、## 小节、列表、可以用一个简单表格。语言口语化、简短，像老师讲课，总长 400～800 字。不要承诺收益。\n"
        "严格输出纯 JSON（不要代码块）：{\"level\":数字1-5,\"title\":\"本课标题\",\"markdown\":\"完整Markdown教材\"}"
    )
    try:
        r = requests.post(
            f"{cfg['base_url']}/chat/completions",
            headers={"Authorization": f"Bearer {cfg['api_key']}", "Content-Type": "application/json"},
            json={
                "model": cfg["model"],
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": payload}],
                "temperature": 0.6,
                "max_tokens": 2200,
            },
            timeout=45,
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
        md = str(data.get("markdown") or "").strip()
        if len(md) < 80:
            return None
        lv = int(data.get("level") or level_hint)
        # Enforce progression: no skipping, no going below previous-1
        if prev_level is not None:
            lv = max(max(1, prev_level - 1), min(lv, prev_level + 1))
        lv = max(1, min(5, lv))
        title = str(data.get("title") or "").strip() or LEVELS[lv - 1]["topic"]
        return lv, title, md
    except Exception as exc:  # noqa: BLE001
        log.warning("AI lesson generation failed: %s", exc)
        return None


def generate_lesson_from_comic(db: Any, username: str, comic: dict[str, Any], story: dict[str, Any]) -> dict[str, Any]:
    """Generate + persist a new personalised lesson (replaces the previous one)."""
    prev = get_latest_lesson(db, username)
    prev_level = prev["level"] if prev else None
    hint = prev_level if prev_level is not None else _next_level(None, story)
    res = _llm_lesson(hint, prev_level, comic, story)
    if res:
        level, title, md = res
    else:
        level = hint
        title, md = _fallback_lesson(level, comic, story)
    _save_lesson(db, username, level, title, md, str(comic.get("title") or ""))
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
