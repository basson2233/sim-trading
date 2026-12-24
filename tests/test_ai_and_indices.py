"""Tests for S&P 500 / NASDAQ indices endpoint and AI Video Advisor endpoints."""
import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture(autouse=True)
def _isolate_ai_env(monkeypatch):
    """Keep unit tests deterministic without hitting live local Ollama/Gemini."""
    monkeypatch.setenv("DISABLE_LIVE_IMAGE_GEN", "1")
    monkeypatch.setenv("SILICONFLOW_API_KEY", "")
    monkeypatch.setenv("GOOGLE_TTS_ENABLED", "0")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.setenv("VERTEX_PROJECT", "")
    monkeypatch.setenv("OLLAMA_URL", "")
    monkeypatch.setenv("OLLAMA_MODEL", "")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("MOSS_API_KEY", "")
    monkeypatch.setenv("MOSS_API_URL", "https://studio.mosi.cn/api/v1/audio/speech")


def _authed_client(feed):
    app = create_app(db_path=":memory:", feed=feed, pending_interval=0)
    c = TestClient(app, follow_redirects=False)
    r = c.post(
        "/api/auth/register",
        json={
            "email": "aitest@example.com",
            "password": "correct-horse-1",
            "password_confirm": "correct-horse-1",
        },
    )
    assert r.status_code == 200
    return c


def test_indices_requires_auth_and_returns_sp500_nasdaq(feed):
    app = create_app(db_path=":memory:", feed=feed, pending_interval=0)
    anon = TestClient(app, follow_redirects=False)
    assert anon.get("/api/indices").status_code == 401

    c = _authed_client(feed)
    r = c.get("/api/indices")
    assert r.status_code == 200
    indices = r.json()["indices"]
    assert len(indices) == 2
    assert indices[0]["symbol"] == "^GSPC"
    assert indices[1]["symbol"] == "^IXIC"


def test_register_assist_prefill_and_video_action(feed):
    app = create_app(db_path=":memory:", feed=feed, pending_interval=0)
    c = TestClient(app, follow_redirects=False)
    r = c.post("/api/ai/register-assist", json={"message": "幫我填寫開戶資料，用戶名 Alex_HKU"})
    assert r.status_code == 200
    data = r.json()
    assert data["action"] == "analyzing"
    assert data["prefill"]["username"] == "Alex_HKU"


def test_ai_chat_executes_us_order_and_warns_on_concentration(feed):
    c = _authed_client(feed)

    # Buy small AAPL position -> analyzing action, no risk warning
    r1 = c.post("/api/ai/chat", json={"message": "買入 10 股 AAPL"})
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["portfolio_updated"] is True
    assert d1["is_risk_warning"] is False
    assert d1["action"] == "analyzing"

    # Buy concentrated NVDA position (>50% of $1M -> >$500k; SimFeed NVDA ~150 -> 4000 shares ~$600k)
    r2 = c.post("/api/ai/chat", json={"message": "買入 4000 股 NVDA"})
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["portfolio_updated"] is True
    assert d2["is_risk_warning"] is True
    assert d2["action"] == "warning"

    # Static advisor portrait & lip-sync frames are reachable
    for fname in ("idle.jpg", "talk1.jpg", "talk2.jpg"):
        img = c.get(f"/static/images/advisor/{fname}")
        assert img.status_code == 200, fname


def test_ai_chat_natural_chinese_sell_all_and_company_names(feed):
    c = _authed_client(feed)

    # Buy using Chinese numerals + Chinese company name
    r_buy1 = c.post("/api/ai/chat", json={"message": "买入十股苹果"})
    assert r_buy1.status_code == 200
    assert r_buy1.json()["portfolio_updated"] is True

    r_buy2 = c.post("/api/ai/chat", json={"message": "买 20 股英伟达"})
    assert r_buy2.status_code == 200
    assert r_buy2.json()["portfolio_updated"] is True

    # Sell half of NVDA
    r_half = c.post("/api/ai/chat", json={"message": "卖出一半英伟达"})
    assert r_half.status_code == 200
    assert r_half.json()["portfolio_updated"] is True
    pf_mid = c.get("/api/me/portfolio").json()
    nvda_mid = next(p for p in pf_mid["positions"] if p["symbol"] == "NVDA")
    assert int(nvda_mid["qty"]) == 10

    # Sell ALL stocks ("卖出全部股票")
    r_all = c.post("/api/ai/chat", json={"message": "卖出全部股票"})
    assert r_all.status_code == 200
    d_all = r_all.json()
    assert d_all["portfolio_updated"] is True
    assert "AAPL" in d_all["reply"] and "NVDA" in d_all["reply"]
    pf_end = c.get("/api/me/portfolio").json()
    assert pf_end["positions"] == []


def test_gemini_function_calling_loop(feed, monkeypatch):
    """Verify multi-turn Gemini 2.5 Flash Function Calling executes real engine orders."""
    c = _authed_client(feed)
    monkeypatch.setenv("GEMINI_API_KEY", "fake-test-key")

    st = c.get("/api/ai/status").json()
    assert st["connected"] is True
    assert st["model"] == "gemini-2.5-flash"

    calls = []

    class FakeResp:
        def __init__(self, payload):
            self.status_code = 200
            self._payload = payload

        def json(self):
            return self._payload

    def fake_post(url, json=None, timeout=15):
        calls.append(json)
        if len(calls) == 1:
            return FakeResp({
                "candidates": [{
                    "content": {
                        "role": "model",
                        "parts": [{
                            "functionCall": {
                                "name": "place_us_order",
                                "args": {"symbol": "MSFT", "side": "BUY", "qty": 5, "reason": "穩健配置"},
                            }
                        }],
                    }
                }]
            })
        return FakeResp({
            "candidates": [{
                "content": {
                    "role": "model",
                    "parts": [{"text": "已按您的需求為您買入 5 股微軟 (MSFT)，目前組合結構非常穩健！"}],
                }
            }]
        })

    monkeypatch.setattr("app.ai_agent.requests.post", fake_post)
    r = c.post("/api/ai/chat", json={"message": "我想穩健一點，幫我配置點微軟"})
    assert r.status_code == 200
    data = r.json()
    assert data["ai_mode"] == "gemini-2.5-flash"
    assert data["portfolio_updated"] is True
    assert "place_us_order" in data["tools_used"]
    assert "MSFT" in data["reply"]

    pf = c.get("/api/me/portfolio").json()
    msft = next(p for p in pf["positions"] if p["symbol"] == "MSFT")
    assert int(msft["qty"]) == 5


def test_moss_tts_nano_proxy(feed, monkeypatch):
    """Verify /api/ai/tts returns 503 when unconfigured and streams audio when MOSS is configured."""
    app = create_app(db_path=":memory:", feed=feed, pending_interval=0)
    c = TestClient(app, follow_redirects=False)

    monkeypatch.delenv("MOSS_API_KEY", raising=False)
    monkeypatch.setenv("MOSS_API_URL", "https://studio.mosi.cn/api/v1/audio/speech")
    assert c.post("/api/ai/tts", json={"text": "你好"}).status_code == 503

    monkeypatch.setenv("MOSS_API_KEY", "fake-moss-key")

    class FakeAudioResp:
        status_code = 200
        content = b"RIFF....WAVEfmt "
        headers = {"content-type": "audio/wav"}

    monkeypatch.setattr("app.ai_agent.requests.post", lambda *a, **kw: FakeAudioResp())
    r = c.post("/api/ai/tts", json={"text": "歡迎來到私人銀行專櫃"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("audio/wav")
    assert r.content == b"RIFF....WAVEfmt "

    st = c.get("/api/ai/status").json()
    assert st["tts_connected"] is True
    assert st["tts_model"] == "moss-tts-nano"


def test_mcp_rpc_and_guest_order_boundary(feed):
    """Verify MCP JSON-RPC tools/list & tools/call enforce AUTH_REQUIRED for guests."""
    app = create_app(db_path=":memory:", feed=feed, pending_interval=0)
    guest = TestClient(app, follow_redirects=False)

    # 1. Guest register-assist must refuse placing orders before registration
    r_ord = guest.post("/api/ai/register-assist", json={"message": "立即下單買入 AAPL"})
    assert r_ord.status_code == 200
    assert "註冊" in r_ord.json()["reply"]

    # 2. MCP initialize + tools/list
    init_r = guest.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert init_r.status_code == 200
    assert init_r.json()["result"]["serverInfo"]["name"] == "sim-trading-mcp"

    list_r = guest.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    tools = list_r.json()["result"]["tools"]
    by_name = {t["name"]: t for t in tools}
    assert by_name["get_stock_quote"]["annotations"]["availableNow"] is True
    assert by_name["place_us_order"]["annotations"]["authRequired"] is True
    assert by_name["place_us_order"]["annotations"]["availableNow"] is False

    # 3. MCP tools/call blocks guest from placing order with AUTH_REQUIRED
    call_r = guest.post("/mcp", json={
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": "place_us_order", "arguments": {"symbol": "AAPL", "side": "BUY", "qty": 10}},
    })
    assert call_r.json()["result"]["isError"] is True
    assert call_r.json()["result"]["structuredContent"]["code"] == "AUTH_REQUIRED"

    # 4. Authenticated user chat + trade is saved to story-context (ready for comic generator)
    authed = _authed_client(feed)
    authed.post("/api/ai/chat", json={"message": "買入 5 股 AAPL"})
    story_r = authed.get("/api/me/story-context")
    assert story_r.status_code == 200
    story = story_r.json()
    assert len(story["recent_trades"]) >= 1
    assert len(story["recent_conversations"]) >= 2
    assert any("AAPL" in m["text"] for m in story["recent_conversations"])

    # 5. Real-time comic avatar generation (female-only) & AI swap command
    av = guest.post("/api/ai/avatar/generate", json={"style_prompt": "清新風格"}).json()
    assert av["ok"] is True and av["gender"] == "female"
    swap = guest.post("/api/ai/register-assist", json={"message": "幫我換一張漫畫風格的圖"}).json()
    assert swap.get("avatar_url") and "shinkai_base.png" in swap["avatar_url"]

    # 6. Dynamic scene + multi-page educational comic strip
    sc = guest.post("/api/ai/scene/generate", json={"scene_prompt": "holding tablet in trading room", "gender": "male"}).json()
    assert sc["ok"] is True and sc["image_url"]
    strip = authed.post("/api/ai/comic-strip", json={"gender": "female"}).json()
    assert strip["ok"] is True and 3 <= len(strip["panels"]) <= 8


def test_ai_history_list_selective_delete_and_clear(feed):
    """Verify users can list, selectively delete, and clear their own AI chat history without touching others."""
    app = create_app(db_path=":memory:", feed=feed, pending_interval=0)
    u1 = TestClient(app, follow_redirects=False)
    u2 = TestClient(app, follow_redirects=False)

    assert u1.get("/api/me/ai-history").status_code == 401

    assert u1.post(
        "/api/auth/register",
        json={"email": "hist1@example.com", "password": "correct-horse-1", "password_confirm": "correct-horse-1"},
    ).status_code == 200
    assert u2.post(
        "/api/auth/register",
        json={"email": "hist2@example.com", "password": "correct-horse-1", "password_confirm": "correct-horse-1"},
    ).status_code == 200

    u1.post("/api/ai/chat", json={"message": "查看 AAPL 報價"})
    u1.post("/api/ai/chat", json={"message": "買入 3 股 NVDA"})
    u2.post("/api/ai/chat", json={"message": "查看 MSFT 報價"})

    h1 = u1.get("/api/me/ai-history").json()["messages"]
    h2 = u2.get("/api/me/ai-history").json()["messages"]
    assert len(h1) == 4
    assert len(h2) == 2

    # User 2 must not be able to delete User 1's message IDs
    cross_del = u2.post("/api/me/ai-history/delete", json={"ids": [h1[0]["id"], h1[1]["id"]]}).json()
    assert cross_del["ok"] is True and cross_del["deleted"] == 0
    assert len(u1.get("/api/me/ai-history").json()["messages"]) == 4

    # User 1 selectively deletes their first user+assistant exchange
    del_res = u1.post("/api/me/ai-history/delete", json={"ids": [h1[0]["id"], h1[1]["id"]]}).json()
    assert del_res["ok"] is True and del_res["deleted"] == 2
    rem1 = u1.get("/api/me/ai-history").json()["messages"]
    assert len(rem1) == 2
    assert all("AAPL" not in m["text"] for m in rem1)

    # Deleted messages also disappear from /api/me/story-context
    story1 = u1.get("/api/me/story-context").json()
    assert len(story1["recent_conversations"]) == 2
    assert all("AAPL" not in m["text"] for m in story1["recent_conversations"])

    # Clear all remaining messages for User 1; User 2 remains untouched
    clr = u1.delete("/api/me/ai-history").json()
    assert clr["ok"] is True and clr["deleted"] == 2
    assert u1.get("/api/me/ai-history").json()["messages"] == []
    assert len(u2.get("/api/me/ai-history").json()["messages"]) == 2






def test_custom_and_random_character_avatar(feed):
    app = create_app(db_path=":memory:", feed=feed, pending_interval=0)
    c = TestClient(app, follow_redirects=False)
    r = c.post("/api/ai/avatar/generate", json={"character": "戴眼镜的短发学姐，穿米色风衣"}).json()
    assert r["ok"] is True and r["character"].startswith("戴眼镜") and r["gender"] == "female"
    r2 = c.post("/api/ai/avatar/generate", json={"random_character": True}).json()
    assert r2["ok"] is True and r2["avatar_url"]
    from app.comic_avatar import _build_comic_prompt, _character_gender
    assert "戴眼镜的短发学姐" in _build_comic_prompt("", character="戴眼镜的短发学姐")
    assert _character_gender("温和的男导师") == "male"
    assert c.post("/api/ai/scene/generate", json={"scene_prompt": "x", "character": "短发学姐"}).json()["ok"] is True


def test_ai_lesson_generated_after_comic_and_replaces_previous(feed):
    import time
    c = _authed_client(feed)
    assert c.get("/api/me/ai-lesson").json()["lesson"] is None
    levels = c.get("/api/me/ai-lesson").json()["levels"]
    assert [l["level"] for l in levels] == [1, 2, 3]

    strip = c.post("/api/ai/comic-strip", json={"gender": "female"}).json()
    assert strip["ok"] is True and strip.get("lesson_generating") is True
    lesson = None
    for _ in range(50):
        d = c.get("/api/me/ai-lesson").json()
        if d["lesson"] and not d["generating"]:
            lesson = d["lesson"]
            break
        time.sleep(0.1)
    assert lesson and lesson["level"] == 1 and "第一步" in lesson["markdown"]

    # Regenerating never auto-upgrades: level only advances after answering the quiz right
    r = c.post("/api/me/ai-lesson/generate").json()
    assert r["lesson"]["id"] != lesson["id"]
    assert r["lesson"]["level"] == 1


def test_ai_quiz_grading_and_3_pick_1_recommendations_and_boost(feed, monkeypatch):
    """Verify AI lesson 5-Q quiz strips answers on GET, grades server-side,
    recommends 3 unheld stocks, supports 1-click buy (RTH & CLOSED), unlocks 1% boost,
    and refreshes 3 new picks excluding newly bought stock."""
    from app.ai_lessons import _get_raw_quiz

    c = _authed_client(feed)
    # Buy AAPL first so AAPL is already held and should NOT be in the 3 recommendations
    assert c.post("/api/me/orders", json={"symbol": "AAPL", "side": "BUY", "type": "MARKET", "qty": 2}).status_code == 200

    gen = c.post("/api/me/ai-lesson/generate").json()
    lesson = gen["lesson"]
    recs = gen["recommendations"]

    # 1. Public quiz: 3 questions (1 per level Lv.1-3), answers stripped, answer-gated progress
    quiz = lesson["quiz"]
    assert quiz["total"] == 3 and quiz["passScore"] == 1 and quiz["perLevel"] == 1
    assert [q["level"] for q in quiz["questions"]] == [1, 2, 3]
    assert quiz["current_level"] == 1 and quiz["lv3_passed"] is False
    for q in quiz["questions"]:
        assert "answer" not in q and "explain" not in q
        assert len(q["choices"]) == 4

    # 2. 3 stock recommendations do not include held AAPL
    rec_syms = [it["symbol"] for it in recs["items"]]
    assert len(rec_syms) == 3 and "AAPL" not in rec_syms
    assert recs["completed_buy"] is False and recs["can_boost"] is False

    # 3. Answer-gated levels
    uname = c.get("/api/me/portfolio").json()["username"]
    _, raw_qs, _ = _get_raw_quiz(c.app.state.engine.db, uname)
    ans = {q["level"]: q for q in raw_qs}

    def submit(lv, right=True):
        q = ans[lv]
        pick = q["answer"] if right else ("A" if q["answer"] != "A" else "B")
        return c.post("/api/me/ai-lesson/quiz/submit", json={"answers": {q["id"]: pick}}).json()

    bad = submit(1, right=False)
    assert bad["passed"] is False and bad["current_level"] == 1 and bad["leveled_up"] is False
    # Regenerating keeps level 1 (never auto-upgrades)
    assert c.post("/api/me/ai-lesson/generate").json()["lesson"]["level"] == 1
    _, raw_qs, _ = _get_raw_quiz(c.app.state.engine.db, uname)
    ans = {q["level"]: q for q in raw_qs}

    g1 = submit(1)
    assert g1["passed"] is True and g1["current_level"] == 2 and g1["leveled_up"] is True
    assert g1["recommendations"]["can_boost"] is False
    g2 = submit(2)
    assert g2["current_level"] == 3 and g2["lv3_passed"] is False
    # Lv.3 not passed yet: buying a pick still cannot boost
    pick1 = rec_syms[0]
    qb = c.post("/api/me/ai-lesson/quick-buy", json={"symbol": pick1, "qty": 1})
    assert qb.status_code == 200
    assert c.post("/api/me/ai-lesson/boost").status_code == 400
    g3 = submit(3)
    assert g3["passed"] is True and g3["lv3_passed"] is True
    recs3 = g3["recommendations"]
    assert recs3["lv3_passed"] is True and recs3["can_boost"] is True
    assert recs3["eligible_buy_usd"] > 0 and recs3["max_boost_buy_usd"] == 100000.0

    # 4. Quick-buy above the USD 100,000 cap is rejected
    assert c.post("/api/me/ai-lesson/quick-buy", json={"symbol": rec_syms[1], "qty": 10_000_000}).status_code == 400

    # 5. Boost = +1% of eligible bought amount (not of account equity), once only
    eligible = recs3["eligible_buy_usd"]
    pf_before = c.get("/api/me/portfolio").json()
    cash_before = next(a["cash"] for a in pf_before["accounts"] if a["currency"] == "USD")
    b_res = c.post("/api/me/ai-lesson/boost")
    assert b_res.status_code == 200
    b_body = b_res.json()
    assert b_body["credited"] is True
    assert b_body["amount"] == round(eligible * 0.01, 2)
    assert b_body["amount"] <= 1000.0
    pf_after = c.get("/api/me/portfolio").json()
    cash_after = next(a["cash"] for a in pf_after["accounts"] if a["currency"] == "USD")
    assert abs(cash_after - cash_before - b_body["amount"]) < 0.02
    assert c.post("/api/me/ai-lesson/boost").status_code == 400

    next_syms = [it["symbol"] for it in b_body["recommendations"]["items"]]
    assert len(next_syms) == 3
    assert "AAPL" not in next_syms and pick1 not in next_syms

    # 6. Quick-buy during CLOSED session queues a LIMIT order and still satisfies completed_buy
    monkeypatch.setenv("SIM_FORCE_SESSION", "CLOSED")
    feed.session = "CLOSED"
    pick2 = next_syms[0]
    qb_closed = c.post("/api/me/ai-lesson/quick-buy", json={"symbol": pick2, "qty": 1})
    assert qb_closed.status_code == 200
    qc = qb_closed.json()
    assert qc["order"]["type"] == "LIMIT" and qc["order"]["status"] == "PENDING"
    assert qc["recommendations"]["completed_buy"] is True
    assert pick2 in qc["recommendations"]["bought_symbols"]


def test_manga_lesson_pages_and_unified_ai_library_history(feed):
    """Verify AI lessons include manga textbook pages, past comics & lessons are preserved
    in unified /api/me/ai-library, page images attach back cleanly, and users cannot access others' items."""
    import time

    app = create_app(db_path=":memory:", feed=feed, pending_interval=0)
    u1 = TestClient(app, follow_redirects=False)
    u2 = TestClient(app, follow_redirects=False)

    assert u1.get("/api/me/ai-library").status_code == 401
    assert u1.post(
        "/api/auth/register",
        json={"email": "lib1@example.com", "password": "correct-horse-1", "password_confirm": "correct-horse-1"},
    ).status_code == 200
    assert u2.post(
        "/api/auth/register",
        json={"email": "lib2@example.com", "password": "correct-horse-1", "password_confirm": "correct-horse-1"},
    ).status_code == 200

    # 1. Generate Comic #1 -> triggers background Lesson #1
    strip = u1.post("/api/ai/comic-strip", json={"gender": "female"}).json()
    assert strip["ok"] is True and strip.get("comic_id")
    comic_id = strip["comic_id"]

    lesson1 = None
    for _ in range(50):
        d = u1.get("/api/me/ai-lesson").json()
        if d["lesson"] and not d["generating"]:
            lesson1 = d["lesson"]
            break
        time.sleep(0.1)
    assert lesson1 is not None
    assert len(lesson1["pages"]) >= 4
    assert lesson1["pages"][0]["image_url"]
    lesson1_id = lesson1["id"]

    # 2. Generate Lesson #2 -> Lesson #1 is preserved (not deleted!)
    lesson2 = u1.post("/api/me/ai-lesson/generate").json()["lesson"]
    assert lesson2["id"] != lesson1_id
    assert len(lesson2["pages"]) >= 4

    # 3. Render page 2 of Comic #1 on demand and verify it persists back onto the saved comic record
    p2 = u1.post("/api/ai/comic-page", json={
        "visual_prompt": "university mentor pointing at chalkboard chart",
        "page_num": 2,
        "record_kind": "comic",
        "record_id": comic_id,
        "page_index": 1,
    }).json()
    assert p2["ok"] is True and p2["image_url"]

    saved_comic = u1.get(f"/api/me/ai-library/comic/{comic_id}").json()
    assert saved_comic["kind"] == "comic"
    assert saved_comic["panels"][1]["image_url"] == p2["image_url"]

    # 4. Unified library contains both Comic #1 and Lesson #1 + Lesson #2
    lib = u1.get("/api/me/ai-library").json()
    assert lib["counts"]["comic"] == 1
    assert lib["counts"]["lesson"] == 2
    assert lib["counts"]["all"] == 3

    # 5. Another user cannot read or delete User 1's library records
    assert u2.get(f"/api/me/ai-library/comic/{comic_id}").status_code == 404
    assert u2.get(f"/api/me/ai-library/lesson/{lesson1_id}").status_code == 404
    assert u2.delete(f"/api/me/ai-library/comic/{comic_id}").json()["deleted"] is False

    # 6. Historical lesson #1 can still be opened intact with its pages & quiz
    hist_l1 = u1.get(f"/api/me/ai-library/lesson/{lesson1_id}").json()
    assert hist_l1["kind"] == "lesson"
    assert hist_l1["id"] == lesson1_id
    assert len(hist_l1["pages"]) >= 4 and len(hist_l1["quiz"]["questions"]) == 3

    # 7. Delete Comic #1 removes it cleanly while leaving lessons intact
    del_res = u1.delete(f"/api/me/ai-library/comic/{comic_id}").json()
    assert del_res["ok"] is True and del_res["deleted"] is True
    lib_after = u1.get("/api/me/ai-library").json()
    assert lib_after["counts"]["comic"] == 0 and lib_after["counts"]["lesson"] == 2


def test_two_agent_story_and_ppt_lesson_pipeline(feed, monkeypatch):
    """Verify two-agent pipeline (Agent 1 director plan -> Agent 2 story + long-term investing PPT courseware),
    fallback story+PPT structure, and distinct scene_mode prompts in comic_avatar."""
    import json as _json
    from app.comic_avatar import _build_shinkai_classroom_prompt, _build_shinkai_ppt_prompt, _build_shinkai_story_prompt

    # 1. Verify distinct visual prompt builders per scene_mode
    story_p = _build_shinkai_story_prompt("midnight dorm desk with glowing laptop")
    ppt_p = _build_shinkai_ppt_prompt("explaining compounding curve")
    cls_p = _build_shinkai_classroom_prompt("chalkboard lesson")
    assert "midnight dorm desk" in story_p and "university classroom" not in story_p
    assert "presentation screen" in ppt_p
    assert "university classroom" in cls_p

    # 2. Offline fallback still outputs director_note, real-life story pages, and PPT slides
    c = _authed_client(feed)
    fb = c.post("/api/me/ai-lesson/generate").json()["lesson"]
    assert fb["director_note"]
    assert any(p["mode"] == "story" for p in fb["pages"])
    ppt_pages = [p for p in fb["pages"] if p["mode"] == "ppt"]
    assert len(ppt_pages) >= 2 and len(ppt_pages[0]["ppt_slide"]["bullets"]) >= 2

    # 3. Verify Two-Stage Advisor-First orchestration:
    # Stage 1 (AI Advisor decides & writes textbook + 3 quiz Qs) -> Stage 2 (reads finished textbook & derives comic_prompt)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://api.siliconflow.cn/v1")

    recorded_calls = []
    stage1_payload = {
        "level": 2,
        "director_note": "顾问决策：先切入凌晨宿舍看盘焦虑，再用 PPT 讲清时间复利，配 3 道自测题。",
        "title": "别在深夜盯K线：用长期配置睡个好觉",
        "pages": [
            {
                "mode": "story",
                "location": "港大宿舍・深夜",
                "title": "第一步：深夜盯着屏幕睡不着",
                "bubbles": [{"speaker": "student", "text": "半夜还在刷分时图！"}],
                "caption": "宿舍灯光昏暗，短线波动放大了每一次情绪起伏。",
                "key_point": "频繁盯短期价格只会加剧焦虑，对长期收益无益。",
            },
            {
                "mode": "ppt",
                "location": "理财导师研讨室·投影幕",
                "title": "第二步：PPT 拆解时间复利规律",
                "bubbles": [{"speaker": "mentor", "text": "看长期复利对比！"}],
                "caption": "导师用对比数据说明长期持有的复利威力。",
                "key_point": "时间站在耐心的分散投资者这一边。",
                "ppt_slide": {
                    "deck_tag": "Lv.2 基础・长期投资 PPT",
                    "slide_title": "时间复利 vs 频繁短线折腾",
                    "metric_left": {"label": "短线追涨杀跌", "value": "易错过大涨日"},
                    "metric_right": {"label": "核心资产长期拿住", "value": "复利效应滚雪球"},
                    "bullets": [
                        "错过十年内涨幅最大的几天，总回报可能腰斩。",
                        "跨行业搭配 SPY/JNJ 等资产能显著平滑回撤。",
                        "设定长期买入理由，减少情绪化盘中操作。",
                    ],
                },
            },
            {
                "mode": "story",
                "location": "维港黄昏步道",
                "title": "第三步：合上电脑走出宿舍",
                "bubbles": [{"speaker": "student", "text": "睡安稳觉最稳当！"}],
                "caption": "走出研讨室，准备完成 3 题小测并挑选 1 只互补长期资产。",
                "key_point": "小测及格 + 3 选 1 实战建仓。",
            },
        ],
        "questions": [],
        "portfolio_summary": "建议建立长期跨行业核心底仓。",
        "recommendations": [{"symbol": "SPY", "name": "标普500 ETF", "sector": "宽基ETF", "reason": "长期稳健核心底仓"}],
    }
    stage2_payload = {
        "comic_prompt": "围绕教材《别在深夜盯K线》，从宿舍深夜焦虑特写切入研讨室复利PPT对比，最后维港海风释怀。",
        "page_prompts": [
            {"page": 1, "visual_prompt": "over-the-shoulder midnight dorm desk phone chart closeup"},
            {"page": 2, "visual_prompt": "medium shot female advisor pointing at bright projector chart"},
            {"page": 3, "visual_prompt": "wide scenic harbour promenade sunset relaxed smile"},
        ],
    }

    class FakeResp:
        def __init__(self, obj):
            self.status_code = 200
            self._obj = obj

        def json(self):
            return {"choices": [{"message": {"content": _json.dumps(self._obj, ensure_ascii=False)}}]}

    def fake_post(url, **kw):
        recorded_calls.append(kw.get("json"))
        if len(recorded_calls) == 1:
            return FakeResp(stage1_payload)
        return FakeResp(stage2_payload)

    monkeypatch.setattr("requests.post", fake_post)
    two_stage_res = c.post("/api/me/ai-lesson/generate").json()["lesson"]
    assert len(recorded_calls) == 2
    # Stage 2 receives the completed textbook from Stage 1
    stage2_user_msg = recorded_calls[1]["messages"][1]["content"]
    assert "别在深夜盯K线：用长期配置睡个好觉" in stage2_user_msg
    assert "第一步：深夜盯着屏幕睡不着" in stage2_user_msg
    assert two_stage_res["director_note"] == stage1_payload["director_note"]
    assert two_stage_res["comic_prompt"] == stage2_payload["comic_prompt"]
    assert two_stage_res["pages"][0]["visual_prompt"] == stage2_payload["page_prompts"][0]["visual_prompt"]
    assert two_stage_res["pages"][0]["mode"] == "story"
    assert two_stage_res["pages"][1]["mode"] == "ppt"
    assert len(two_stage_res["quiz"]["questions"]) == 3 and two_stage_res["quiz"]["passScore"] == 1
    assert len(two_stage_res["pages"][1]["ppt_slide"]["bullets"]) == 3


def test_bubble_stage_direction_stripping_multi_split_and_location_clean(feed):
    """Verify stage directions are stripped from bubbles, tickers preserved, long lines split into
    multiple short bubbles, parenthetical camera notes stripped from location, and lessons store clean bubbles."""
    from app.ai_lessons import clean_location_label, clean_spoken_bubble_text, normalize_page_bubbles

    raw_line = "主角（边走边打字，一个字一个字敲进备忘录）：今天先把科技股和 (SPY) 仓位记下来！而且以后绝不再半夜盯分时图瞎折腾了。"
    cleaned = clean_spoken_bubble_text(raw_line)
    assert "主角" not in cleaned and "备忘录" not in cleaned
    assert "(SPY)" in cleaned

    bubbles = normalize_page_bubbles(None, fallback_dialogue=raw_line, default_speaker="student")
    assert 2 <= len(bubbles) <= 3
    for b in bubbles:
        assert len(b["text"]) <= 22
        assert "主角" not in b["text"] and "边走边打字" not in b["text"]

    loc = clean_location_label("江边黄昏散步（手机备忘录打开，水面被夕阳染成一条金线）")
    assert loc == "江边黄昏散步"

    c = _authed_client(feed)
    lesson = c.post("/api/me/ai-lesson/generate").json()["lesson"]
    for pg in lesson["pages"]:
        assert "（" not in pg.get("location", "")
        assert isinstance(pg.get("bubbles"), list) and len(pg["bubbles"]) >= 1
        for b in pg["bubbles"]:
            assert len(b["text"]) <= 22 and "主角（" not in b["text"]


def test_comic_strip_uses_only_recent_10_conversations(feed, monkeypatch):
    """Verify /api/me/story-context and /api/ai/comic-strip strictly use only the latest 10 conversations
    and exclude earlier conversations and pre-window trades."""
    import json as _json
    import time as _time

    c = _authed_client(feed)

    # Turns 1-3: early conversations + an early JPM trade that must be excluded once >10 turns exist
    assert c.post("/api/ai/chat", json={"message": "買入 2 股 JPM"}).status_code == 200
    assert c.post("/api/ai/chat", json={"message": "早期對話2：討論 EARLY_TOPIC_ORCL 走勢"}).status_code == 200
    assert c.post("/api/ai/chat", json={"message": "早期對話3：繼續問 EARLY_TOPIC_ORCL"}).status_code == 200
    _time.sleep(0.03)

    # Turns 4-13: the most recent 10 conversations
    for i in range(1, 11):
        r = c.post("/api/ai/chat", json={"message": f"最近對話第{i}次：想了解 NEW_TOPIC_NVDA 長線估值"})
        assert r.status_code == 200

    story = c.get("/api/me/story-context").json()
    assert story["recent_turn_count"] == 10
    assert len(story["recent_conversations"]) == 20
    all_story_text = "\n".join(m["text"] for m in story["recent_conversations"])
    assert "EARLY_TOPIC_ORCL" not in all_story_text
    assert "JPM" not in all_story_text
    assert all(t.get("symbol") != "JPM" for t in story["recent_trades"])
    assert "最近對話第1次" in all_story_text and "最近對話第10次" in all_story_text

    # Capture LLM payload for /api/ai/comic-strip
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://api.siliconflow.cn/v1")
    recorded_bodies = []

    class FakeResp:
        def __init__(self, obj):
            self.status_code = 200
            self._obj = obj

        def json(self):
            return {"choices": [{"message": {"content": _json.dumps(self._obj, ensure_ascii=False)}}]}

    comic_reply = {
        "title": "NVDA 长线估值课堂",
        "lesson": "只聚焦最近 10 次讨论的 NVDA 估值问题。",
        "panels": [
            {
                "title": "第 1 格",
                "caption": "课堂上讨论最近十次聊到的 NVDA 估值。",
                "bubbles": [{"speaker": "student", "text": "NVDA 长线估值怎么看？"}],
                "visual_prompt": "university classroom discussion",
            },
            {
                "title": "第 2 格",
                "caption": "老师讲解估值与增长匹配度。",
                "bubbles": [{"speaker": "mentor", "text": "看盈利增速和现金流。"}],
                "visual_prompt": "mentor pointing at whiteboard chart",
            },
            {
                "title": "第 3 格",
                "caption": "学生总结纪律。",
                "bubbles": [{"speaker": "student", "text": "我明白了！"}],
                "visual_prompt": "student taking notes at sunset",
            },
        ],
    }

    def fake_post(url, **kw):
        body = kw.get("json") or {}
        if "chat/completions" in str(url):
            recorded_bodies.append(body)
        return FakeResp(comic_reply)

    monkeypatch.setattr("requests.post", fake_post)
    strip = c.post("/api/ai/comic-strip", json={"gender": "female"}).json()
    assert strip["ok"] is True

    comic_call = next(
        b for b in recorded_bodies
        if b.get("messages") and "recent_10_dialogues" in (b["messages"][0].get("content") or "")
    )
    user_payload_str = comic_call["messages"][1]["content"]
    user_payload = _json.loads(user_payload_str)
    assert len(user_payload["recent_10_dialogues"]) == 10
    assert "EARLY_TOPIC_ORCL" not in user_payload_str
    assert "JPM" not in _json.dumps(user_payload["recent_trades"])
    assert "最近對話第1次" in user_payload_str and "最近對話第10次" in user_payload_str


def test_ai_quiz_manga_ppt_hint_no_spoiler_and_caching(feed):
    """Verify POST /api/me/ai-lesson/quiz/hint generates a Manga-Style PPT hint without leaking the
    answer key, caches subsequent lookups, persists lazy hint artwork, and supports static quiz stems."""
    from app.ai_lessons import _strip_answer_spoiler

    # Verify anti-spoiler sanitizer removes direct answer-letter leaks
    sanitized = _strip_answer_spoiler("这道题答案是 B，直接选B就能过。", "B")
    assert "答案是 B" not in sanitized and "选B" not in sanitized

    c = _authed_client(feed)
    lesson = c.post("/api/me/ai-lesson/generate").json()["lesson"]
    q0 = lesson["quiz"]["questions"][0]

    # 1. First request generates and caches Manga-Style PPT hint
    r1 = c.post(
        "/api/me/ai-lesson/quiz/hint",
        json={"lesson_id": lesson["id"], "question_id": q0["id"], "question_num": 1},
    )
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["ok"] is True and d1["cached"] is False
    assert d1["lesson_id"] == lesson["id"]
    hint = d1["hint"]
    assert hint["mode"] == "ppt"
    assert isinstance(hint["bubbles"], list) and len(hint["bubbles"]) >= 1
    assert isinstance(hint["ppt_slide"], dict) and len(hint["ppt_slide"]["bullets"]) >= 2
    assert "answer" not in hint

    # 2. Second request hits persistent DB cache
    r2 = c.post(
        "/api/me/ai-lesson/quiz/hint",
        json={"lesson_id": lesson["id"], "question_id": q0["id"], "question_num": 1},
    )
    assert r2.status_code == 200
    assert r2.json()["cached"] is True

    # 3. Lazy artwork attach persists hint image_url in ai_lessons.hints_json
    pg_res = c.post(
        "/api/ai/comic-page",
        json={
            "visual_prompt": hint["visual_prompt"],
            "page_num": 1,
            "scene_mode": "ppt",
            "record_kind": "quiz_hint",
            "record_id": lesson["id"],
            "question_id": q0["id"],
        },
    ).json()
    assert pg_res["ok"] is True and pg_res["image_url"]

    d3 = c.post(
        "/api/me/ai-lesson/quiz/hint",
        json={"lesson_id": lesson["id"], "question_id": q0["id"], "question_num": 1},
    ).json()
    assert d3["cached"] is True
    assert d3["hint"]["image_url"] == pg_res["image_url"]

    # 4. Static / standalone curriculum quiz questions also receive a Manga-Style PPT hint
    r4 = c.post(
        "/api/me/ai-lesson/quiz/hint",
        json={
            "question_id": "static-q1",
            "question_num": 1,
            "stem": "為什麼要分散投資？",
            "choices": [{"key": "A", "text": "集中一隻"}, {"key": "B", "text": "降低單一風險"}],
        },
    )
    assert r4.status_code == 200
    d4 = r4.json()
    assert d4["ok"] is True and d4["hint"]["mode"] == "ppt"
    assert len(d4["hint"]["ppt_slide"]["bullets"]) >= 2


def test_ai_agent_lists_and_cancels_pending_orders_and_mcp_tool(feed, monkeypatch):
    """Verify AI advisor & MCP tools inspect and cancel pending unfilled orders via both local fallback
    and DeepSeek tool calling."""
    import json as _json

    app = create_app(db_path=":memory:", feed=feed, pending_interval=0)
    guest = TestClient(app, follow_redirects=False)

    # 1. MCP lists pending order tools and enforces guest auth boundary
    tools_res = guest.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()
    tool_names = {t["name"] for t in tools_res["result"]["tools"]}
    assert "get_pending_orders" in tool_names
    assert "cancel_pending_orders" in tool_names
    guest_call = guest.post("/mcp", json={
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "cancel_pending_orders", "arguments": {"cancel_all": True}},
    }).json()
    assert guest_call["result"]["isError"] is True
    assert guest_call["result"]["structuredContent"]["code"] == "AUTH_REQUIRED"

    # 2. Authenticate and place a BUY LIMIT MSFT order far below market ($10) so it stays PENDING
    c = _authed_client(feed)
    ord_r = c.post(
        "/api/me/orders",
        json={"symbol": "MSFT", "side": "BUY", "type": "LIMIT", "qty": 1, "limit_price": 10.0},
    )
    assert ord_r.status_code == 200 and ord_r.json()["status"] == "PENDING"
    assert len(c.get("/api/me/orders?status=PENDING").json()) == 1

    # 3. Local fallback cancels pending order on natural Chinese command
    chat_res = c.post("/api/ai/chat", json={"message": "把我那个未成交订单取消掉"}).json()
    assert chat_res["portfolio_updated"] is True
    assert "MSFT" in chat_res["reply"]
    assert len(c.get("/api/me/orders?status=PENDING").json()) == 0

    # 4. Place another pending limit order & test DeepSeek tool loop receives pending_orders and executes cancel_pending_orders
    ord_r2 = c.post(
        "/api/me/orders",
        json={"symbol": "AAPL", "side": "BUY", "type": "LIMIT", "qty": 2, "limit_price": 10.0},
    )
    assert ord_r2.status_code == 200 and ord_r2.json()["status"] == "PENDING"
    oid2 = ord_r2.json()["id"]

    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://api.siliconflow.cn/v1")
    ds_calls = []

    class FakeResp:
        def __init__(self, msg):
            self.status_code = 200
            self._msg = msg

        def json(self):
            return {"choices": [{"message": self._msg}]}

    def fake_post(url, **kw):
        body = kw.get("json") or {}
        ds_calls.append(body)
        if len(ds_calls) == 1:
            return FakeResp({
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "id": "call_cancel_1",
                    "type": "function",
                    "function": {"name": "cancel_pending_orders", "arguments": _json.dumps({"order_id": oid2})},
                }],
            })
        return FakeResp({
            "role": "assistant",
            "content": "[BEAT: 已经帮你核对并取消掉未成交的挂单啦！ | SCENE: smiling advisor closing tablet]\n[SUGGESTIONS: 查看现金余额 | 重新挂限价单 | 看大盘走势]",
        })

    monkeypatch.setattr("requests.post", fake_post)
    ds_res = c.post("/api/ai/chat", json={"message": "取消我的未成交订单"}).json()
    assert ds_res["portfolio_updated"] is True
    assert "cancel_pending_orders" in ds_res["tools_used"]
    assert "pending_orders" in ds_calls[0]["messages"][1]["content"]
    assert "AAPL" in ds_calls[0]["messages"][1]["content"]
    assert len(c.get("/api/me/orders?status=PENDING").json()) == 0


def test_custom_art_style_and_randomized_comic_prompts(feed, monkeypatch):
    """Verify resolve_art_style defaults to Makoto Shinkai when blank, honors arbitrary custom styles
    without forcing Makoto Shinkai, and passes randomized creative structure/locations to the comic LLM."""
    import json as _json
    from app.comic_avatar import _build_shinkai_story_prompt, resolve_art_style

    def_prefix, def_label = resolve_art_style("")
    assert "Makoto Shinkai" in def_prefix and def_label == "新海诚风"

    cust_prefix, cust_label = resolve_art_style("赛博朋克霓虹风")
    assert "Makoto Shinkai" not in cust_prefix
    assert "cyberpunk" in cust_prefix.lower()
    assert cust_label == "赛博朋克霓虹风"

    story_prompt = _build_shinkai_story_prompt("sitting in neon night cafe", art_style="水墨国风漫画")
    assert "Makoto Shinkai" not in story_prompt
    assert "水墨国风漫画" in story_prompt

    c = _authed_client(feed)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://api.siliconflow.cn/v1")
    recorded_prompts = []

    class FakeResp:
        def __init__(self, obj):
            self.status_code = 200
            self._obj = obj

        def json(self):
            return {"choices": [{"message": {"content": _json.dumps(self._obj, ensure_ascii=False)}}]}

    comic_obj = {
        "title": "茶餐厅里的分散实验",
        "lesson": "别把鸡蛋全塞进同一个篮子里。",
        "panels": [
            {"title": "第1格", "caption": "茶餐厅里看着手机曲线皱眉。", "bubbles": [{"speaker": "student", "text": "怎么全绿了？"}], "visual_prompt": "cafe booth close-up"},
            {"title": "第2格", "caption": "顾问拿起两杯冻柠茶做对比。", "bubbles": [{"speaker": "mentor", "text": "你看两杯配比！"}], "visual_prompt": "holding two drinks playfully"},
            {"title": "第3格", "caption": "餐巾纸上画出核心比例。", "bubbles": [{"speaker": "student", "text": "原来这么直观！"}], "visual_prompt": "top-down napkin sketch"},
        ],
    }

    def fake_post(url, **kw):
        body = kw.get("json") or {}
        if "chat/completions" in str(url):
            recorded_prompts.append(body)
        return FakeResp(comic_obj)

    monkeypatch.setattr("requests.post", fake_post)
    strip = c.post("/api/ai/comic-strip", json={"gender": "female", "art_style": "水墨国风漫画"}).json()
    assert strip["ok"] is True
    assert strip["art_style"] == "水墨国风漫画"
    assert strip["style_label"] == "水墨国风漫画"

    comic_req = next(
        b for b in recorded_prompts
        if b.get("messages") and "narrative_structure_seed" in (b["messages"][1].get("content") or "")
    )
    user_payload = _json.loads(comic_req["messages"][1]["content"])
    assert user_payload["art_style"] == "水墨国风漫画"
    assert len(user_payload["suggested_locations"]) >= 3
    assert len(user_payload["suggested_camera_actions"]) >= 3

    saved = c.get(f"/api/me/ai-library/comic/{strip['comic_id']}").json()
    assert saved["art_style"] == "水墨国风漫画"


def test_advisor_inspects_textbook_writes_prompt_brief_and_feeds_generators(feed, monkeypatch):
    """Verify AI advisor & MCP can inspect the user's current textbook + comic, write prompt briefs for
    the generator AI, and pass those prompt directives into comic & two-agent textbook generation."""
    import json as _json

    app = create_app(db_path=":memory:", feed=feed, pending_interval=0)
    guest = TestClient(app, follow_redirects=False)

    # 1. MCP exposes inspect_user_textbook & submit_generator_prompt with guest auth gate
    tools_res = guest.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()
    names = {t["name"] for t in tools_res["result"]["tools"]}
    assert "inspect_user_textbook" in names
    assert "submit_generator_prompt" in names
    g_call = guest.post("/mcp", json={
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "inspect_user_textbook", "arguments": {}},
    }).json()
    assert g_call["result"]["isError"] is True
    assert g_call["result"]["structuredContent"]["code"] == "AUTH_REQUIRED"

    # 2. Authenticate, buy a stock, generate a textbook lesson, and inspect via REST & MCP resource
    c = _authed_client(feed)
    assert c.post("/api/me/orders", json={"symbol": "NVDA", "side": "BUY", "type": "MARKET", "qty": 5}).status_code == 200
    lesson = c.post("/api/me/ai-lesson/generate").json()["lesson"]
    assert lesson["id"] >= 1

    insp = c.get("/api/me/ai-lesson/inspect").json()
    assert insp["has_lesson"] is True
    assert insp["lesson"]["id"] == lesson["id"]
    assert len(insp["lesson"]["pages"]) >= 3

    mcp_res = c.post("/mcp", json={
        "jsonrpc": "2.0",
        "id": 3,
        "method": "resources/read",
        "params": {"uri": "sim://account/textbook"},
    }).json()
    mcp_bundle = _json.loads(mcp_res["result"]["contents"][0]["text"])
    assert mcp_bundle["has_lesson"] is True and mcp_bundle["lesson"]["id"] == lesson["id"]

    # 3. Local fallback advisor inspects textbook and saves generator prompt brief
    fb_chat = c.post("/api/ai/chat", json={"message": "帮我看看我的教材并写一段提示词给生成教材的AI"}).json()
    assert fb_chat["generator_brief"] is not None
    assert "inspect_user_textbook" in fb_chat["tools_used"]
    assert "submit_generator_prompt" in fb_chat["tools_used"]
    assert c.get("/api/me/ai-generator-brief").json()["brief"]["prompt_text"]

    # 4. DeepSeek advisor tool loop reads textbook -> submits custom brief -> flows into comic & two-agent lesson generators
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://api.siliconflow.cn/v1")
    recorded = []
    step_idx = {"n": 0}
    custom_directive = "重点用港铁通勤与双线对比剧情拆解NVDA单一科技股暴跌25%的压力测试，画风偏热带赛博霓虹"

    class FakeResp:
        def __init__(self, payload):
            self.status_code = 200
            self._payload = payload

        def json(self):
            return {"choices": [{"message": self._payload}]}

    def fake_post(url, **kw):
        body = kw.get("json") or {}
        if "chat/completions" not in str(url):
            return FakeResp({"content": "{}"})
        recorded.append(body)
        sys_txt = (body.get("messages") or [{}])[0].get("content") or ""
        user_txt = (body.get("messages") or [{}, {}])[1].get("content") or ""

        # Advisor tool-calling flow
        if "inspect_user_textbook" in sys_txt:
            step_idx["n"] += 1
            if step_idx["n"] == 1:
                return FakeResp({
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "inspect_user_textbook", "arguments": "{}"}}],
                })
            if step_idx["n"] == 2:
                return FakeResp({
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{
                        "id": "c2",
                        "type": "function",
                        "function": {
                            "name": "submit_generator_prompt",
                            "arguments": _json.dumps({
                                "target": "both",
                                "suggestions": "目前教材对高波动单一芯片股回撤体会不够直观，建议改用压力测试情景。",
                                "prompt_text": custom_directive,
                                "art_style": "赛博朋克霓虹风",
                                "trigger_now": False,
                            }, ensure_ascii=False),
                        },
                    }],
                })
            return FakeResp({
                "role": "assistant",
                "content": "[BEAT: 我刚读完了你的教材！ | SCENE: smiling advisor holding glowing textbook tablet]\n[BEAT: 已给生成AI写好压力测试提示词。 | SCENE: mentor pointing at neon chart]\n[SUGGESTIONS: 按提示词重生成 | 改为黑白日漫 | 查看当前小测]",
            })

        # Comic strip scriptwriter flow
        if "narrative_structure_seed" in user_txt:
            return FakeResp({
                "role": "assistant",
                "content": _json.dumps({
                    "title": "NVDA 暴跌测试",
                    "lesson": "单票暴跌时跨行业底仓能救命。",
                    "panels": [
                        {"title": "第1格", "caption": "港铁车厢看跌。", "bubbles": [{"speaker": "student", "text": "跌了这么多！"}], "visual_prompt": "mtr train shot"},
                        {"title": "第2格", "caption": "双线对比沙盘。", "bubbles": [{"speaker": "mentor", "text": "看看对冲曲线。"}], "visual_prompt": "split comparison"},
                        {"title": "第3格", "caption": "定下配置纪律。", "bubbles": [{"speaker": "student", "text": "学会分散了！"}], "visual_prompt": "neon station exit"},
                    ],
                }, ensure_ascii=False),
            })

        # Two-stage textbook pipeline (Stage 1 Advisor textbook+quiz -> Stage 2 Manga Prompt Director)
        if "Stage 1" in sys_txt:
            return FakeResp({
                "role": "assistant",
                "content": _json.dumps({
                    "level": 2,
                    "director_note": "按顾问指令加入地铁通勤暴跌沙盘测试。",
                    "title": "地铁暴跌演习：如何稳住 NVDA 波动",
                    "pages": [
                        {"mode": "story", "location": "港铁车厢", "title": "第一步：暴跌模拟", "bubbles": [{"speaker": "student", "text": "回撤这么痛！"}], "caption": "地铁车厢模拟回撤。", "key_point": "分散可减震。"},
                        {"mode": "ppt", "location": "创客白板室", "title": "第二步：PPT 拆解", "bubbles": [{"speaker": "mentor", "text": "看回撤对称表。"}], "caption": "对比单押与宽基。", "key_point": "跌50%需涨100%回本。", "ppt_slide": {"deck_tag": "长期风控", "slide_title": "回撤非对称数学", "bullets": ["要点1", "要点2", "要点3"]}},
                        {"mode": "story", "location": "天台花园", "title": "第三步：立下纪律", "bubbles": [{"speaker": "student", "text": "立刻去分散！"}], "caption": "天台决定调仓。", "key_point": "执行组合再平衡。"},
                    ],
                    "questions": [],
                    "portfolio_summary": "NVDA 占比偏高，建议补入宽基与消费。",
                    "recommendations": [{"symbol": "SPY", "name": "标普500 ETF", "sector": "宽基ETF", "reason": "核心分散底仓"}],
                }, ensure_ascii=False),
            })
        return FakeResp({
            "role": "assistant",
            "content": _json.dumps({
                "comic_prompt": "在港铁与天台之间演绎NVDA 25%暴跌压力测试与跨行业配置对比。",
                "page_prompts": [
                    {"page": 1, "visual_prompt": "mtr phone view"},
                    {"page": 2, "visual_prompt": "seminar screen"},
                    {"page": 3, "visual_prompt": "rooftop wide shot"},
                ],
            }, ensure_ascii=False),
        })

    monkeypatch.setattr("requests.post", fake_post)

    ds_chat = c.post("/api/ai/chat", json={"message": "帮我看下当前教材并写一段提示词给生成AI"}).json()
    assert ds_chat["generator_brief"]["prompt_text"] == custom_directive
    assert ds_chat["generator_brief"]["art_style"] == "赛博朋克霓虹风"

    # Both /api/ai/comic-strip and /api/me/ai-lesson/generate must receive advisor_prompt_directive automatically!
    recorded.clear()
    strip = c.post("/api/ai/comic-strip", json={"gender": "female"}).json()
    assert strip["ok"] is True and strip["art_style"] == "赛博朋克霓虹风"
    comic_call = next(b for b in recorded if "narrative_structure_seed" in (b["messages"][1]["content"] or ""))
    assert custom_directive in comic_call["messages"][1]["content"]

    recorded.clear()
    regen_les = c.post("/api/me/ai-lesson/generate").json()["lesson"]
    assert regen_les["art_style"] == "赛博朋克霓虹风"
    assert any(custom_directive in (b["messages"][1]["content"] or "") for b in recorded)


def test_advisor_portrait_has_no_tablet_card_overlay(feed, monkeypatch):
    """Ensure AI advisor portrait no longer mounts data-comic-card or emits tablet_card quote overlays."""
    from pathlib import Path

    ai_agent_js = (Path(__file__).resolve().parent.parent / "static" / "ai-agent.js").read_text(encoding="utf-8")
    assert "data-comic-card" not in ai_agent_js
    assert "comic-tablet-card" not in ai_agent_js

    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://api.siliconflow.cn/v1")
    step_idx = {"n": 0}

    class FakeResp:
        def __init__(self, payload):
            self.status_code = 200
            self._payload = payload

        def json(self):
            return {"choices": [{"message": self._payload}]}

    def fake_post(url, **kw):
        if "chat/completions" not in str(url):
            return FakeResp({"content": "{}"})
        step_idx["n"] += 1
        if step_idx["n"] == 1:
            return FakeResp({
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "q1", "type": "function", "function": {"name": "get_stock_quote", "arguments": '{"symbol": "NVDA"}'}},
                ],
            })
        return FakeResp({
            "role": "assistant",
            "content": "英伟达目前报价已放在聊天正文里供你参考。\n[SUGGESTIONS: 看大盘走势 | 查其他美股 | 评估持仓风险]",
        })

    monkeypatch.setattr("requests.post", fake_post)
    c = _authed_client(feed)
    res = c.post("/api/ai/chat", json={"message": "看看英伟达现在怎么样"}).json()
    assert "tablet_card" not in res
    assert "get_stock_quote" in res.get("tools_used", [])


def test_find_mentioned_symbols_handles_chinese_boundaries_and_unlisted_tickers():
    from app.ai_agent import _find_mentioned_symbols

    assert _find_mentioned_symbols("帮我配置10%asts 其余的资金怎么分配你觉得") == ["ASTS"]
    assert _find_mentioned_symbols("是买入asts这个股票 如果不够资金就卖出一些股票然后买入") == ["ASTS"]
    assert _find_mentioned_symbols("买nvda") == ["NVDA"]
    assert _find_mentioned_symbols("查aapl股价") == ["AAPL"]
    assert _find_mentioned_symbols("我想了解AI行业怎么配置ETF") == []


def test_openai_loop_handles_multi_round_orders_and_never_falls_back_after_tools(feed, monkeypatch):
    """Ensure multi-step allocations (>4 tool rounds) finish cleanly and summarize executed orders
    instead of silently dropping tools_used and returning a generic fallback reply."""
    import json as _json

    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://api.siliconflow.cn/v1")
    step = {"n": 0}

    class FakeResp:
        def __init__(self, msg):
            self.status_code = 200
            self._msg = msg

        def json(self):
            return {"choices": [{"message": self._msg}]}

    def fake_post(url, **kw):
        step["n"] += 1
        # Simulate 5 consecutive tool-call rounds (exceeded the old 4-round cap!)
        syms = ["SPY", "JPM", "AAPL", "MSFT", "NVDA"]
        if step["n"] <= 5:
            sym = syms[step["n"] - 1]
            return FakeResp({
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "id": f"ord_{step['n']}",
                    "type": "function",
                    "function": {"name": "place_us_order", "arguments": _json.dumps({"symbol": sym, "side": "BUY", "qty": 1})},
                }],
            })
        return FakeResp({
            "role": "assistant",
            "content": "已经按你的要求配好 SPY、JPM、AAPL、MSFT 和 NVDA 各 1 股！\n[SUGGESTIONS: 查看当前持仓 | 评估组合风险 | 看大盘走势]",
        })

    monkeypatch.setattr("requests.post", fake_post)
    c = _authed_client(feed)
    res = c.post("/api/ai/chat", json={"message": "剩下的90%你帮我分配"}).json()
    assert res["ai_mode"].startswith("deepseek:")
    assert res["portfolio_updated"] is True
    assert "SPY" in res["reply"] and "NVDA" in res["reply"]
    assert "没完全听懂" not in res["reply"]
    assert len(res["tools_used"]) == 5
    # Verify orders were actually filled once each (not double-executed by fallback)
    positions = {p["symbol"]: p["qty"] for p in c.get("/api/me/portfolio").json()["positions"]}
    assert positions == {"SPY": 1, "JPM": 1, "AAPL": 1, "MSFT": 1, "NVDA": 1}



