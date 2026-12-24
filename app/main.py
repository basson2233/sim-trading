"""FastAPI app: JSON API under /api (auth required), login/register pages, trading SPA at /."""
import asyncio
import hmac
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

import requests

from fastapi import BackgroundTasks, Body, Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .auth import AuthError, AuthService, GoogleOAuth, RateLimited
from .auth import OAUTH_STATE_TTL
from .engine import Engine, TradingError
from .market_session import allow_market_orders, market_session_info
from .quotes import RANGES, UnknownSymbol, make_feed
from .symbols import SymbolError, currency_of, lot_size, market_of, normalize
from .universe import suggest_symbols
from .ai_agent import (
    fetch_us_indices,
    generate_educational_comic_strip,
    get_ai_status,
    handle_advisor_chat,
    handle_register_assist,
    synthesize_moss_tts,
)
from .comic_avatar import generate_classroom_comic_page, generate_comic_avatar, generate_comic_scene, get_cached_avatar
from .ai_lessons import (
    LEVELS as LESSON_LEVELS,
    attach_quiz_hint_image,
    attach_rendered_page_image,
    claim_ai_recommendation_boost,
    delete_user_ai_library_item,
    ensure_lesson_schema,
    generate_lesson_from_comic,
    generate_quiz_question_hint,
    get_generator_brief,
    get_hydrated_recommendations,
    get_latest_lesson,
    get_textbook_inspection_bundle,
    get_user_ai_library_item,
    is_generating as lesson_is_generating,
    list_user_ai_library,
    load_persisted_avatar_token,
    persist_avatar_token,
    refresh_user_recommendations,
    save_comic_record,
    save_generator_brief,
    schedule_lesson_generation,
    submit_ai_lesson_quiz,
)
from .cloud_store import (
    clear_user_chat_history,
    delete_chat_messages,
    download_sqlite_from_gcs,
    ensure_chat_schema,
    get_recent_chat_history,
    mirror_trade_to_firestore,
    save_chat_turn,
    schedule_gcs_sync,
    upload_sqlite_to_gcs,
)
from .mcp_server import build_user_story_context, handle_mcp_rpc, list_mcp_tools
from .fighter import ai_stats, compute_fighter_stats
from .rooms import STATUS_FIGHTING, RoomStore, public_fighter
from .curriculum import (
    CURRENT_WEEK_ID,
    CurriculumError,
    draw_questions,
    lesson_path_rel,
    load_lesson_markdown,
    load_mc,
    public_questions,
    public_title,
)

log = logging.getLogger("sim-trading")
ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "static"
COOKIE = "sim_session"
# Candidate pool for /api/symbols/hot (ranked live by US dollar volume: price × volume, top 10 returned)
DEFAULT_HOT_SYMBOLS = [
    "NVDA", "SPY", "QQQ", "TSLA", "AAPL", "MSFT", "AMZN", "META", "GOOGL",
    "AMD", "AVGO", "PLTR", "NFLX", "COIN", "JPM", "BABA", "IWM", "LLY",
]


def data_dir() -> Path:
    """Writable data directory for SQLite and logs.
    Prefer APP_DATA_DIR (Render/Fly disk mount, e.g. /data); else ./data under the project."""
    raw = os.environ.get("APP_DATA_DIR") or os.environ.get("SIM_DATA_DIR")
    path = Path(raw).expanduser() if raw else (ROOT / "data")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _smtp_from_env():
    host = os.environ.get("SMTP_HOST", "").strip()
    sender = os.environ.get("SMTP_FROM", "").strip()
    if not host or not sender:
        return None
    return {"host": host, "port": int(os.environ.get("SMTP_PORT", "587") or 587),
            "user": os.environ.get("SMTP_USER", ""), "password": os.environ.get("SMTP_PASSWORD", ""),
            "from": sender}


def create_app(db_path=None, feed=None, pending_interval=None, cookie_secure=None,
               google=None, dev_show_reset=None, smtp=None, base_url=None, reset_log=None):
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
    except Exception:
        pass
    dd = data_dir()
    db_path = db_path or os.environ.get("SIM_DB", str(dd / "sim_trading.db"))
    if db_path != ":memory:":
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        download_sqlite_from_gcs(db_path)
    feed = feed or make_feed(os.environ.get("PRICE_SOURCE", "auto"))
    engine = Engine(db_path, feed)
    ensure_chat_schema(engine.db)
    ensure_lesson_schema(engine.db)
    auth = AuthService(engine)
    removed = auth.migrate_legacy_users()
    if removed:
        print(f"[migration] removed legacy password-less users: {removed}", flush=True)
    renamed = engine.migrate_google_numeric_usernames()
    if renamed:
        print(f"[migration] google privacy usernames: {renamed}", flush=True)
    # One-shot admin rename via env (set RENAME_USER_FROM + RENAME_USER_TO, redeploy, then unset).
    ren_from = os.environ.get("RENAME_USER_FROM", "").strip()
    ren_to = os.environ.get("RENAME_USER_TO", "").strip()
    if ren_from and ren_to:
        status = engine.rename_user(ren_from, ren_to)
        print(f"[admin] RENAME_USER {ren_from!r} -> {ren_to!r}: {status}", flush=True)
    # One-shot admin delete via env (set DELETE_USER_USERNAME[+EMAIL], redeploy, then unset).
    del_user = os.environ.get("DELETE_USER_USERNAME", "").strip()
    if del_user:
        del_email = os.environ.get("DELETE_USER_EMAIL", "").strip()
        status = engine.delete_user_by_credentials(del_user, del_email or None)
        print(f"[admin] DELETE_USER_USERNAME={del_user!r}: {status}", flush=True)
    interval = pending_interval if pending_interval is not None else float(os.environ.get("PENDING_INTERVAL", 10))
    cookie_name = os.environ.get("SESSION_COOKIE_NAME", "").strip() or COOKIE
    if cookie_secure is None:
        cookie_secure = os.environ.get("COOKIE_SECURE", "0") == "1"
    # Prefer explicit APP_BASE_URL; else Railway/public host; else localhost.
    if base_url is None:
        base_url = os.environ.get("APP_BASE_URL", "").strip()
    if not base_url:
        railway_domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "").strip()
        if railway_domain:
            base_url = f"https://{railway_domain}"
    if not base_url:
        base_url = "http://localhost:8000"
    base_url = base_url.rstrip("/")
    if google is None:
        google = GoogleOAuth(os.environ.get("GOOGLE_CLIENT_ID", ""), os.environ.get("GOOGLE_CLIENT_SECRET", ""),
                             base_url)
    if dev_show_reset is None:
        dev_show_reset = os.environ.get("DEV_SHOW_RESET_LINK", "0") == "1"
    if smtp is None:
        smtp = _smtp_from_env()
    reset_log = reset_log or (dd / "password-resets.log")

    @asynccontextmanager
    async def lifespan(app):
        task = None
        if interval > 0:
            async def loop():
                while True:
                    await asyncio.sleep(interval)
                    try:
                        filled = await asyncio.to_thread(engine.process_pending)
                        if filled:
                            log.info("filled limit orders: %s", filled)
                    except Exception:
                        log.exception("process_pending failed")
            task = asyncio.create_task(loop())
        yield
        if task:
            task.cancel()
        upload_sqlite_to_gcs(db_path)

    app = FastAPI(title="模擬股票交易平台", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.engine = engine
    app.state.auth = auth
    app.state.google = google
    app.state.rooms = RoomStore()

    trusted_hosts = set()
    base_netloc = urlsplit(base_url).netloc
    if base_netloc and base_netloc not in ("localhost:8000", "127.0.0.1:8000"):
        trusted_hosts.add(base_netloc)
        if base_netloc.endswith(".web.app"):
            trusted_hosts.add(base_netloc[:-8] + ".firebaseapp.com")
    for extra in os.environ.get("ALLOWED_HOSTS", "").split(","):
        if extra.strip():
            trusted_hosts.add(extra.strip())

    @app.middleware("http")
    async def same_origin_writes(request: Request, call_next):
        """CSRF defence in depth (on top of SameSite=Lax): reject cross-origin state-changing API calls."""
        if request.method not in ("GET", "HEAD", "OPTIONS") and request.url.path.startswith("/api/"):
            origin = request.headers.get("origin")
            if origin:
                origin_host = urlsplit(origin).netloc
                req_host = request.headers.get("host")
                if origin_host != req_host and origin_host not in trusted_hosts:
                    return JSONResponse({"detail": "跨站請求被拒絕"}, status_code=403)
        return await call_next(request)

    # Conservative CSP: self + inline scripts (login/forgot/reset pages), media video/audio, WS, Google OAuth redirect.
    _CSP = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; "
        "media-src 'self' blob:; "
        "font-src 'self' data:; "
        "connect-src 'self' ws: wss:; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self' https://accounts.google.com"
    )

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(self), camera=()")
        response.headers.setdefault("Content-Security-Policy", _CSP)
        return response

    def guard(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except RateLimited as e:
            raise HTTPException(status_code=429, detail=str(e))
        except AuthError as e:
            raise HTTPException(status_code=401, detail=str(e))
        except (TradingError, SymbolError, UnknownSymbol, CurriculumError) as e:
            raise HTTPException(status_code=400, detail=str(e))

    def current_user(request: Request):
        user = auth.session_user(request.cookies.get(cookie_name))
        if not user:
            raise HTTPException(status_code=401, detail="請先登入")
        return user

    def set_session_cookie(resp: Response, token: str):
        resp.set_cookie(cookie_name, token, max_age=auth.session_ttl, httponly=True, samesite="lax",
                        secure=cookie_secure, path="/")

    def client_ip(request: Request):
        return request.client.host if request.client else "?"

    # ------------------------------------------------------------- models
    class RegisterIn(BaseModel):
        # username optional+ignored: server assigns privacy handle u###### (same as Google)
        username: Optional[str] = None
        password: str
        password_confirm: str
        email: str

    class ForgotIn(BaseModel):
        email: str

    class ResetIn(BaseModel):
        token: str
        password: str
        password_confirm: str

    class ChangeEmailIn(BaseModel):
        current_password: str
        email: str

    class LoginIn(BaseModel):
        email: str
        password: str

    class ChangeUsernameIn(BaseModel):
        username: str

    class ChangePwIn(BaseModel):
        current_password: Optional[str] = None
        new_password: str
        new_password_confirm: str

    class OrderIn(BaseModel):
        symbol: str
        side: str
        type: str = "MARKET"
        qty: float
        limit_price: Optional[float] = None
        reason: Optional[str] = None  # optional; blank/omit → null; max 500 after trim
        # optional: "extended" forces LIMIT-only rules; omit = use live session
        session: Optional[str] = None

    class ReasonIn(BaseModel):
        reason: Optional[str] = None  # omit/blank clears; max 500 after trim

    # ------------------------------------------------------------- auth API
    @app.post("/api/auth/register")
    def register(body: RegisterIn, request: Request, response: Response):
        # body.username ignored; assigned handle returned so FE can show it
        user = guard(auth.register, body.password, body.password_confirm, body.email,
                     ip=client_ip(request))
        set_session_cookie(response, auth.create_session(user["id"]))
        schedule_gcs_sync(db_path)
        return {"username": user["username"]}

    @app.post("/api/auth/login")
    def login(body: LoginIn, request: Request, response: Response):
        user = guard(auth.authenticate, body.email, body.password, ip=client_ip(request))
        old = request.cookies.get(cookie_name)
        if old:
            auth.delete_session(old)  # rotate session on login
        set_session_cookie(response, auth.create_session(user["id"]))
        schedule_gcs_sync(db_path)
        return {"username": user["username"]}

    @app.post("/api/auth/logout")
    def logout(request: Request, response: Response):
        auth.delete_session(request.cookies.get(cookie_name))
        response.delete_cookie(cookie_name, path="/", httponly=True, samesite="lax", secure=cookie_secure)
        return {"ok": True}

    @app.get("/api/auth/providers")
    def providers():
        return {"google": google.enabled}

    @app.get("/api/auth/me")
    def me(user=Depends(current_user)):
        return guard(auth.profile, user["id"])

    @app.post("/api/auth/forgot")
    def forgot(body: ForgotIn, request: Request):
        return guard(auth.request_password_reset, body.email, base_url, dev_show=dev_show_reset, smtp=smtp,
                     log_path=reset_log, ip=client_ip(request))

    @app.post("/api/auth/reset")
    def reset_pw(body: ResetIn):
        return guard(auth.reset_password, body.token, body.password, body.password_confirm)

    @app.post("/api/auth/change-email")
    def change_email(body: ChangeEmailIn, user=Depends(current_user)):
        guard(auth.change_email, user["id"], body.current_password, body.email)
        return {"ok": True}

    @app.post("/api/auth/change-username")
    def change_username(body: ChangeUsernameIn, user=Depends(current_user)):
        return guard(auth.change_username, user["id"], body.username)

    @app.post("/api/auth/change-password")
    def change_password(body: ChangePwIn, request: Request, user=Depends(current_user)):
        guard(auth.change_password, user["id"], body.current_password, body.new_password,
              body.new_password_confirm, keep_token=request.cookies.get(cookie_name))
        return {"ok": True}

    # ------------------------------------------------------------- market data (auth required)
    @app.get("/api/health")
    def health():
        try:
            q = feed.quote("AAPL")
        except Exception as e:  # pragma: no cover
            return {"ok": True, "price_source": "error", "error": str(e)}
        return {"ok": True, "price_mode": os.environ.get("PRICE_SOURCE", "auto"), "price_source": q.source}

    def _require_admin_key(request: Request) -> None:
        """Constant-time check of X-Admin-Key against ADMIN_API_KEY."""
        expected = (os.environ.get("ADMIN_API_KEY") or "").strip()
        if not expected:
            raise HTTPException(status_code=503, detail="admin disabled")
        got = request.headers.get("X-Admin-Key") or ""
        if not hmac.compare_digest(got, expected):
            raise HTTPException(status_code=401, detail="unauthorized")

    async def _admin_purge_cleanup(rooms: RoomStore, sockets, remaining_rooms) -> None:
        for room in remaining_rooms:
            try:
                await rooms.broadcast_views(room, "room")
            except Exception:
                log.exception("admin purge broadcast failed")
        for ws in sockets:
            try:
                await ws.close(code=4401)
            except Exception:
                pass

    @app.get("/api/admin/users/{user_id}")
    def admin_get_user(user_id: int, request: Request):
        """Privacy-safe user lookup for the admin UI (no email/password/google_sub)."""
        _require_admin_key(request)
        summary = engine.admin_user_summary(user_id)
        if not summary:
            raise HTTPException(status_code=404, detail="user not found")
        return summary

    @app.delete("/api/admin/users/{user_id}")
    async def admin_delete_user(user_id: int, request: Request, background_tasks: BackgroundTasks):
        """Delete user by id: purge room seats, wipe all related DB rows."""
        _require_admin_key(request)
        summary = engine.admin_user_summary(user_id)
        if not summary:
            raise HTTPException(status_code=404, detail="user not found")
        username = summary["username"]
        rooms: RoomStore = request.app.state.rooms
        sockets, remaining = rooms.purge_user(username)
        result = engine.delete_user_by_id(user_id)
        if not result.get("deleted"):
            # Race: wiped from rooms but row gone — still report not found
            raise HTTPException(status_code=404, detail="user not found")
        if sockets or remaining:
            background_tasks.add_task(_admin_purge_cleanup, rooms, sockets, remaining)
        return {
            "ok": True,
            "id": result["id"],
            "username": result["username"],
            "deleted": True,
        }

    @app.get("/api/symbols/suggest")
    def symbols_suggest(q: str = Query("", max_length=64), limit: int = Query(10, ge=1, le=25),
                        user=Depends(current_user)):
        """Autocomplete: match built-in US symbols by code prefix or name."""
        return {"query": q, "results": suggest_symbols(q, limit)}

    _yahoo_list_cache: dict[str, tuple[float, list[dict]]] = {}

    def _fetch_yahoo_list(tab_name: str, count: int = 12) -> list[dict]:
        """Fetch live Most Active or Trending Now US tickers from Yahoo Finance (60s TTL cache)."""
        now = time.time()
        cached = _yahoo_list_cache.get(tab_name)
        if cached and now - cached[0] < 60:
            return cached[1]
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        out: list[dict] = []
        try:
            if tab_name == "most_active":
                r = requests.get(
                    "https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved"
                    f"?formatted=false&lang=en-US&region=US&scrIds=most_actives&count={count}",
                    headers=headers,
                    timeout=6,
                )
                if r.status_code == 200:
                    quotes = ((r.json().get("finance", {}).get("result") or [{}])[0].get("quotes") or [])
                    for q in quotes:
                        raw_sym = (q.get("symbol") or "").strip()
                        if not raw_sym or "." in raw_sym or "^" in raw_sym or "=" in raw_sym:
                            continue
                        try:
                            sym = normalize(raw_sym)
                        except SymbolError:
                            continue
                        price = q.get("regularMarketPrice")
                        vol = q.get("regularMarketVolume")
                        chg_pct = q.get("regularMarketChangePercent")
                        dv = round(float(price) * float(vol), 2) if (price is not None and vol is not None) else None
                        out.append({
                            "symbol": sym,
                            "name": q.get("shortName") or q.get("longName") or sym,
                            "price": round(float(price), 2) if price is not None else None,
                            "changePct": round(float(chg_pct), 2) if chg_pct is not None else None,
                            "volume": vol,
                            "dollarVolume": dv,
                            "price_source": "yahoo",
                        })
                        if len(out) >= 10:
                            break
            elif tab_name == "trending":
                r = requests.get(
                    f"https://query1.finance.yahoo.com/v1/finance/trending/US?count={count}",
                    headers=headers,
                    timeout=6,
                )
                if r.status_code == 200:
                    quotes = ((r.json().get("finance", {}).get("result") or [{}])[0].get("quotes") or [])
                    for q in quotes:
                        raw_sym = (q.get("symbol") or "").strip()
                        if not raw_sym or "." in raw_sym or "^" in raw_sym or "=" in raw_sym or "-" in raw_sym:
                            continue
                        try:
                            sym = normalize(raw_sym)
                        except SymbolError:
                            continue
                        item = {"symbol": sym, "price_source": "yahoo"}
                        try:
                            lq = engine._quote(sym)
                            item["price"] = round(float(lq.price), 2)
                            item["changePct"] = round(float(lq.change_pct), 2)
                            item["volume"] = lq.volume
                            item["dollarVolume"] = round(lq.dollar_volume, 2) if lq.dollar_volume is not None else None
                        except Exception:
                            pass
                        out.append(item)
                        if len(out) >= 10:
                            break
        except Exception as exc:
            log.warning("Yahoo %s fetch failed: %s", tab_name, exc)
        if out:
            _yahoo_list_cache[tab_name] = (now, out)
        return out

    @app.get("/api/symbols/hot")
    def symbols_hot(symbols: Optional[str] = Query(None, max_length=256),
                    tab: str = Query("turnover", max_length=32),
                    user=Depends(current_user)):
        """Hot US symbols: supports Yahoo Finance `most_active` & `trending`, plus `turnover` (dollar volume)."""
        tab_key = (tab or "turnover").strip().lower()
        if symbols is None and tab_key in ("most_active", "trending"):
            yahoo_items = _fetch_yahoo_list(tab_key)
            if yahoo_items:
                return {"tab": tab_key, "source": "yahoo", "symbols": yahoo_items}

        raw = symbols if symbols is not None else ",".join(DEFAULT_HOT_SYMBOLS)
        ordered = []
        seen = set()
        for part in raw.split(","):
            part = (part or "").strip()
            if not part:
                continue
            try:
                sym = normalize(part)
            except SymbolError:
                continue
            if sym in seen:
                continue
            seen.add(sym)
            ordered.append(sym)

        ranked = []
        missing = []
        for sym in ordered:
            try:
                q = engine._quote(sym)
            except TradingError:
                continue
            vol = q.volume
            item = {
                "symbol": sym,
                "price": q.price,
                "volume": vol,
                "dollarVolume": round(q.dollar_volume, 2) if q.dollar_volume is not None else None,
                "session": q.session,
                "price_source": q.price_source,
            }
            if vol is None:
                missing.append(item)
            else:
                ranked.append(item)
        ranked.sort(key=lambda x: x["dollarVolume"], reverse=True)
        out = ranked + missing
        if symbols is None:
            out = out[:10]
        return {"tab": tab_key, "source": "feed", "symbols": out}

    @app.get("/api/quote")
    def quote(symbol: str, user=Depends(current_user)):
        sym = guard(normalize, symbol)
        q = guard(engine._quote, sym)
        lot, known = lot_size(sym)
        d = q.to_dict()
        d.update({"market": market_of(sym), "lot_size": lot, "lot_size_known": known})
        return d

    @app.get("/api/history")
    def history(symbol: str, range: str = Query("1M"), user=Depends(current_user)):
        sym = guard(normalize, symbol)
        r = range.upper()
        if r not in RANGES:
            raise HTTPException(400, f"range 必須係 {', '.join(RANGES)}")
        h = guard(feed.history, sym, r)
        h["currency"] = currency_of(sym)
        return h

    @app.get("/api/market/session")
    def market_session(user=Depends(current_user)):
        """US equity session clock (America/New_York): PRE / RTH / AFTER / CLOSED.
        Extended hours (pre+after) supported; overnight/24h not supported."""
        return market_session_info().to_dict()

    @app.get("/api/indices")
    def us_indices(user=Depends(current_user)):
        """S&P 500 (^GSPC) and NASDAQ (^IXIC) live/simulated index tickers."""
        return {"indices": fetch_us_indices(feed)}

    class AiChatIn(BaseModel):
        message: str
        history: Optional[list[dict]] = None

    @app.get("/api/ai/status")
    def ai_status():
        """Report LLM + MOSS-TTS-Nano connection status."""
        return get_ai_status()

    class TtsIn(BaseModel):
        text: str
        gender: Optional[str] = "female"

    @app.post("/api/ai/tts")
    def ai_tts(body: TtsIn):
        """Synthesize speech via Google Cloud TTS (gender-matched WaveNet) -> OpenMOSS; 503 triggers WebSpeech fallback."""
        result = synthesize_moss_tts(body.text, gender=body.gender or "female")
        if result is None:
            raise HTTPException(status_code=503, detail="語音服務未配置或暫時無法連接")
        audio_bytes, media_type = result
        return Response(content=audio_bytes, media_type=media_type)

    class AvatarGenIn(BaseModel):
        style_prompt: Optional[str] = ""
        exclude_url: Optional[str] = ""
        character: Optional[str] = ""
        random_character: Optional[bool] = False
        art_style: Optional[str] = ""

    class SceneGenIn(BaseModel):
        scene_prompt: str
        gender: Optional[str] = "female"
        exclude_url: Optional[str] = ""
        character: Optional[str] = ""
        art_style: Optional[str] = ""

    class ComicStripIn(BaseModel):
        gender: Optional[str] = "female"
        art_style: Optional[str] = ""
        advisor_prompt: Optional[str] = ""

    class LessonGenIn(BaseModel):
        art_style: Optional[str] = ""
        advisor_prompt: Optional[str] = ""

    class GeneratorBriefIn(BaseModel):
        target: Optional[str] = "both"
        prompt_text: Optional[str] = ""
        art_style: Optional[str] = ""
        suggestions: Optional[str] = ""

    @app.post("/api/ai/avatar/generate")
    def ai_avatar_generate(body: AvatarGenIn):
        """Real-time comic/manga advisor image generation (pre-auth and post-auth)."""
        return generate_comic_avatar(
            style_prompt=body.style_prompt or "",
            exclude_url=body.exclude_url or "",
            character=(body.character or "")[:200],
            random_character=bool(body.random_character),
            art_style=(body.art_style or "")[:80],
        )

    @app.post("/api/ai/scene/generate")
    def ai_scene_generate(body: SceneGenIn):
        """Generate a dynamic comic scene matching the latest dialogue plot/action/location."""
        return generate_comic_scene(
            scene_prompt=body.scene_prompt,
            gender=body.gender or "female",
            exclude_url=body.exclude_url or "",
            character=(body.character or "")[:200],
            art_style=(body.art_style or "")[:80],
        )

    class ComicPageIn(BaseModel):
        visual_prompt: str
        page_num: Optional[int] = 1
        scene_mode: Optional[str] = "classroom"
        record_kind: Optional[str] = ""
        record_id: Optional[int] = None
        page_index: Optional[int] = None
        question_id: Optional[str] = ""
        art_style: Optional[str] = ""

    @app.post("/api/ai/comic-strip")
    def ai_comic_strip(body: Optional[ComicStripIn] = Body(default=None), user=Depends(current_user)):
        """Generate an AI-decided multi-page (3-8 pages) FinTech educational comic book from real trades & chats."""
        brief = get_generator_brief(engine.db, user["username"])
        comic_brief_applies = bool(brief and brief.get("target") in ("comic", "both"))
        lesson_brief_applies = bool(brief and brief.get("target") in ("lesson", "both"))

        raw_style = ((body.art_style if body else "") or "").strip()[:80]
        effective_style = raw_style or ((brief.get("art_style") or "").strip()[:80] if comic_brief_applies else "")
        raw_prompt = ((body.advisor_prompt if body else "") or "").strip()[:800]
        effective_prompt = raw_prompt or ((brief.get("prompt_text") or "").strip()[:800] if comic_brief_applies else "")
        lesson_prompt = raw_prompt or ((brief.get("prompt_text") or "").strip()[:800] if lesson_brief_applies else "")

        gender = (body.gender if body else "") or "female"
        story = guard(build_user_story_context, engine, user["username"], 10)
        comic = generate_educational_comic_strip(
            story,
            gender=gender,
            art_style=effective_style,
            advisor_prompt=effective_prompt,
        )
        if isinstance(comic, dict) and comic.get("ok"):
            comic_id = save_comic_record(engine.db, user["username"], comic)
            comic["comic_id"] = comic_id
            schedule_lesson_generation(
                engine.db, user["username"], comic, story,
                on_done=lambda: schedule_gcs_sync(db_path),
                art_style=effective_style,
                advisor_prompt=lesson_prompt,
            )
            schedule_gcs_sync(db_path)
            comic["lesson_generating"] = True
        return comic

    class AiQuizSubmitIn(BaseModel):
        answers: dict
        lesson_id: Optional[int] = None

    class AiQuizHintIn(BaseModel):
        question_id: str
        question_num: int = 1
        lesson_id: Optional[int] = None
        stem: Optional[str] = ""
        choices: Optional[list[dict]] = None
        art_style: Optional[str] = ""

    class QuickBuyIn(BaseModel):
        symbol: str
        qty: int = 1

    @app.get("/api/me/ai-lesson")
    def my_ai_lesson(user=Depends(current_user)):
        """Latest AI-personalised lesson + 5-question quiz + portfolio-based 3-pick-1 stock recommendations."""
        return {
            "lesson": get_latest_lesson(engine.db, user["username"]),
            "generating": lesson_is_generating(user["username"]),
            "levels": LESSON_LEVELS,
            "recommendations": guard(get_hydrated_recommendations, engine, user["username"]),
            "generator_brief": get_generator_brief(engine.db, user["username"]),
        }

    @app.get("/api/me/ai-lesson/inspect")
    def inspect_my_ai_lesson(user=Depends(current_user)):
        """Structured textbook & latest comic inspection bundle for the AI advisor."""
        return get_textbook_inspection_bundle(engine.db, user["username"])

    @app.get("/api/me/ai-generator-brief")
    def get_my_ai_generator_brief(user=Depends(current_user)):
        """Return the active advisor-written prompt brief for the Generator AI."""
        return {"brief": get_generator_brief(engine.db, user["username"])}

    @app.post("/api/me/ai-generator-brief")
    def save_my_ai_generator_brief(body: GeneratorBriefIn, user=Depends(current_user)):
        """Create, update, or clear the advisor-written prompt brief for the Generator AI."""
        saved = save_generator_brief(
            engine.db,
            user["username"],
            prompt_text=body.prompt_text or "",
            target=body.target or "both",
            art_style=body.art_style or "",
            suggestions=body.suggestions or "",
        )
        schedule_gcs_sync(db_path)
        return {"ok": True, "brief": saved}

    @app.post("/api/me/ai-lesson/generate")
    def regenerate_ai_lesson(body: Optional[LessonGenIn] = Body(default=None), user=Depends(current_user)):
        """Generate a lesson + quiz + 3 stock recommendations right now from the latest story context."""
        brief = get_generator_brief(engine.db, user["username"])
        applies = bool(brief and brief.get("target") in ("lesson", "both"))
        raw_style = ((body.art_style if body else "") or "").strip()[:80]
        clean_style = raw_style or ((brief.get("art_style") or "").strip()[:80] if applies else "")
        raw_prompt = ((body.advisor_prompt if body else "") or "").strip()[:800]
        clean_prompt = raw_prompt or ((brief.get("prompt_text") or "").strip()[:800] if applies else "")

        story = guard(build_user_story_context, engine, user["username"], 10)
        lesson = generate_lesson_from_comic(
            engine.db, user["username"], {}, story,
            art_style=clean_style,
            advisor_prompt=clean_prompt,
        )
        schedule_gcs_sync(db_path)
        return {
            "lesson": lesson,
            "generating": False,
            "levels": LESSON_LEVELS,
            "recommendations": guard(get_hydrated_recommendations, engine, user["username"]),
            "generator_brief": brief,
        }

    @app.post("/api/me/ai-lesson/quiz/submit")
    def submit_my_ai_quiz(body: AiQuizSubmitIn, user=Depends(current_user)):
        """Grade and persist the user's AI lesson 5-question quiz attempt."""
        try:
            attempt = submit_ai_lesson_quiz(
                engine.db, user["username"], body.answers or {}, lesson_id=body.lesson_id,
            )
        except ValueError as e:
            raise HTTPException(400, str(e))
        schedule_gcs_sync(db_path)
        return {
            **attempt,
            "recommendations": guard(get_hydrated_recommendations, engine, user["username"]),
        }

    @app.post("/api/me/ai-lesson/quiz/hint")
    def get_my_ai_quiz_hint(body: AiQuizHintIn, user=Depends(current_user)):
        """Generate (or load cached) non-spoiler Manga-Style PPT hint for a quiz question."""
        try:
            res = generate_quiz_question_hint(
                engine.db,
                user["username"],
                question_id=body.question_id,
                question_num=body.question_num,
                lesson_id=body.lesson_id,
                stem=body.stem or "",
                choices=body.choices,
                art_style=(body.art_style or "")[:80],
            )
        except ValueError as e:
            raise HTTPException(400, str(e))
        if not res.get("cached"):
            schedule_gcs_sync(db_path)
        return res

    @app.post("/api/me/ai-lesson/recommend")
    def refresh_ai_recommendations(user=Depends(current_user)):
        """Re-analyze user's current holdings and generate 3 fresh unheld stock recommendations."""
        recs = guard(refresh_user_recommendations, engine, user["username"])
        schedule_gcs_sync(db_path)
        return {"ok": True, "recommendations": recs}

    @app.post("/api/me/ai-lesson/quick-buy")
    def quick_buy_recommended_stock(body: QuickBuyIn, user=Depends(current_user)):
        """One-click buy for one of the recommended stocks (capped at USD 100,000 eligible for +1% boost)."""
        sym = guard(normalize, body.symbol)
        qty = max(1, int(body.qty or 1))
        live_sess = engine.session_fn()
        q = guard(engine._quote, sym)
        est_px = float(q.price) if allow_market_orders(live_sess) else round(float(q.price) * 1.005, 2)
        cur_recs = guard(get_hydrated_recommendations, engine, user["username"])
        already_usd = float(cur_recs.get("filled_buy_usd") or 0.0)
        if est_px * qty + already_usd > 100_000.0 + 1e-6:
            rem = max(0.0, 100_000.0 - already_usd)
            max_q = int(rem // est_px) if est_px > 0 else 0
            raise HTTPException(400, f"推薦股加成買入上限為 USD 100,000（目前最多可再買 {max_q} 股 {sym}）")
        if allow_market_orders(live_sess):
            order_res = guard(
                engine.place_order,
                user["username"], sym, "BUY", "MARKET", qty, None,
                reason="AI 持倉推薦選股（3選1）",
            )
        else:
            limit_px = round(float(q.price) * 1.005, 2)
            order_res = guard(
                engine.place_order,
                user["username"], sym, "BUY", "LIMIT", qty, limit_px,
                reason="AI 持倉推薦選股（3選1）",
            )
        mirror_trade_to_firestore(user["username"], order_res)
        schedule_gcs_sync(db_path)
        return {
            "ok": True,
            "order": order_res,
            "recommendations": guard(get_hydrated_recommendations, engine, user["username"]),
        }

    @app.post("/api/me/ai-lesson/boost")
    def apply_ai_recommendation_boost(user=Depends(current_user)):
        """Credit 1% equity USD bonus after passing quiz + buying 1 of 3 recommended stocks, then refresh picks."""
        res = guard(claim_ai_recommendation_boost, engine, user["username"])
        schedule_gcs_sync(db_path)
        return res

    @app.get("/api/me/ai-library")
    def my_ai_library(limit: int = Query(60, ge=1, le=200), user=Depends(current_user)):
        """List unified creation history of both 投資漫畫 and AI 漫畫教材."""
        return list_user_ai_library(engine.db, user["username"], limit=limit)

    @app.get("/api/me/ai-library/{kind}/{item_id}")
    def get_my_ai_library_item(kind: str, item_id: int, user=Depends(current_user)):
        """Load one historical 投資漫畫 or AI 漫畫教材 for reading."""
        if kind not in ("comic", "lesson"):
            raise HTTPException(400, "無效的記錄類型")
        item = get_user_ai_library_item(engine.db, user["username"], kind, item_id)
        if not item:
            raise HTTPException(404, "找不到該記錄")
        return item

    @app.delete("/api/me/ai-library/{kind}/{item_id}")
    def delete_my_ai_library_item(kind: str, item_id: int, user=Depends(current_user)):
        """Delete a historical 投資漫畫 or AI 漫畫教材 belonging to the logged-in user."""
        if kind not in ("comic", "lesson"):
            raise HTTPException(400, "無效的記錄類型")
        deleted = delete_user_ai_library_item(engine.db, user["username"], kind, item_id)
        if deleted:
            schedule_gcs_sync(db_path)
        return {"ok": True, "deleted": deleted}

    @app.post("/api/ai/comic-page")
    def ai_comic_page(body: ComicPageIn, user=Depends(current_user)):
        """Render a single educational comic/textbook page on demand and persist to history if attached."""
        res = generate_classroom_comic_page(
            body.visual_prompt,
            page_num=int(body.page_num or 1),
            scene_mode=body.scene_mode or "classroom",
            art_style=(body.art_style or "")[:80],
        )
        img_url = str(res.get("image_url") or "")
        persist_avatar_token(engine.db, img_url)
        if (
            body.record_kind in ("comic", "lesson")
            and body.record_id is not None
            and body.page_index is not None
        ):
            attached = attach_rendered_page_image(
                engine.db,
                user["username"],
                body.record_kind,
                int(body.record_id),
                int(body.page_index),
                img_url,
                source=str(res.get("source") or "live-ai"),
            )
            if attached:
                schedule_gcs_sync(db_path)
        elif (
            body.record_kind == "quiz_hint"
            and body.record_id is not None
            and body.question_id
        ):
            attached = attach_quiz_hint_image(
                engine.db,
                user["username"],
                int(body.record_id),
                str(body.question_id),
                img_url,
            )
            if attached:
                schedule_gcs_sync(db_path)
        return res

    @app.get("/api/ai/avatar-image/{token}")
    def ai_avatar_image(token: str):
        """Serve cached or SQLite-persisted comic image from same-origin ('self') to keep CSP strict."""
        item = get_cached_avatar(token) or load_persisted_avatar_token(engine.db, token)
        if not item:
            return FileResponse(STATIC / "images" / "advisor" / "shinkai_base.png", media_type="image/png")
        data, ctype = item
        return Response(content=data, media_type=ctype, headers={"Cache-Control": "public, max-age=3600"})

    @app.post("/api/ai/register-assist")
    def ai_register_assist(body: AiChatIn):
        """Lightweight AI interactive registration guide (available before login, with live quote lookup)."""
        return handle_register_assist(body.message, feed=feed, history=body.history)

    @app.post("/api/ai/chat")
    def ai_advisor_chat(body: AiChatIn, user=Depends(current_user)):
        """Authenticated AI advisor endpoint for voice/text US stock commands & analysis."""
        hist = body.history if body.history is not None else get_recent_chat_history(engine.db, user["username"], limit=6)
        res = guard(handle_advisor_chat, engine, feed, user["username"], body.message, hist)
        save_chat_turn(
            engine.db,
            username=user["username"],
            user_text=body.message,
            assistant_text=res.get("reply") or "",
            ai_mode=res.get("ai_mode") or "",
            tools_used=res.get("tools_used") or [],
            is_risk_warning=bool(res.get("is_risk_warning")),
        )
        if res.get("portfolio_updated"):
            recent = engine.trades(user["username"])
            if recent:
                mirror_trade_to_firestore(user["username"], recent[0])
        schedule_gcs_sync(db_path)
        return res

    class DeleteHistoryIn(BaseModel):
        ids: list[int]

    @app.get("/api/me/ai-history")
    def my_ai_history(limit: int = Query(100, ge=1, le=300), user=Depends(current_user)):
        """List the logged-in user's persisted AI conversation history."""
        return {"messages": get_recent_chat_history(engine.db, user["username"], limit=limit)}

    @app.post("/api/me/ai-history/delete")
    def delete_my_ai_history(body: DeleteHistoryIn, user=Depends(current_user)):
        """Delete selected AI chat messages belonging to the logged-in user."""
        deleted = delete_chat_messages(engine.db, user["username"], body.ids)
        if deleted:
            schedule_gcs_sync(db_path)
        return {"ok": True, "deleted": deleted}

    @app.delete("/api/me/ai-history")
    def clear_my_ai_history(user=Depends(current_user)):
        """Clear all persisted AI chat history for the logged-in user."""
        deleted = clear_user_chat_history(engine.db, user["username"])
        if deleted:
            schedule_gcs_sync(db_path)
        return {"ok": True, "deleted": deleted}

    @app.get("/api/me/story-context")
    def my_story_context(limit: int = Query(10, ge=1, le=50), user=Depends(current_user)):
        """Return structured portfolio + recent trades + AI chat history (for comic generation / AI review)."""
        return guard(build_user_story_context, engine, user["username"], limit)

    @app.get("/api/mcp/tools")
    def mcp_tools_catalog(request: Request):
        """Inspect MCP tool catalog and current session permission boundaries."""
        user = auth.session_user(request.cookies.get(cookie_name))
        return {
            "authenticated": bool(user),
            "tools": list_mcp_tools(authenticated=bool(user)),
        }

    @app.post("/mcp")
    async def mcp_endpoint(request: Request):
        """Standard MCP JSON-RPC 2.0 HTTP endpoint (initialize, tools/list, tools/call, resources/*)."""
        user = auth.session_user(request.cookies.get(cookie_name))
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, status_code=400)
        return handle_mcp_rpc(payload, engine=engine, feed=feed, username=(user["username"] if user else None))

    # ------------------------------------------------------------- the logged-in user's account
    @app.get("/api/me/portfolio")
    def portfolio(user=Depends(current_user)):
        return guard(engine.portfolio, user["username"])

    @app.get("/api/me/orders")
    def orders(status: Optional[str] = None, user=Depends(current_user)):
        return guard(engine.orders, user["username"], status)

    @app.get("/api/me/trades")
    def trades(user=Depends(current_user)):
        return guard(engine.trades, user["username"])

    @app.post("/api/me/orders")
    def place(body: OrderIn, user=Depends(current_user)):
        res = guard(engine.place_order, user["username"], body.symbol, body.side, body.type, body.qty,
                    body.limit_price, reason=body.reason, session=body.session)
        mirror_trade_to_firestore(user["username"], res)
        schedule_gcs_sync(db_path)
        return res

    @app.post("/api/me/orders/{order_id}/cancel")
    def cancel(order_id: int, user=Depends(current_user)):
        res = guard(engine.cancel_order, user["username"], order_id)
        schedule_gcs_sync(db_path)
        return res

    @app.patch("/api/me/orders/{order_id}/reason")
    def patch_order_reason(order_id: int, body: ReasonIn, user=Depends(current_user)):
        """Add or edit trade rationale after place; empty clears. Own orders only."""
        return guard(engine.set_order_reason, user["username"], order_id, body.reason)

    @app.patch("/api/me/trades/{trade_id}/reason")
    def patch_trade_reason(trade_id: int, body: ReasonIn, user=Depends(current_user)):
        """Add or edit rationale on a fill; mirrors onto parent order. Own trades only."""
        return guard(engine.set_trade_reason, user["username"], trade_id, body.reason)

    @app.post("/api/me/reset")
    def reset(user=Depends(current_user)):
        guard(engine.reset, user["username"])
        return {"ok": True}

    @app.get("/api/leaderboard")
    def leaderboard(user=Depends(current_user)):
        return engine.leaderboard()

    @app.get("/api/users/{username}/view")
    def user_public_view(username: str, user=Depends(current_user)):
        """Read-only portfolio + recent trades for any classmate (auth required).
        Reuses engine.portfolio / engine.trades — no email, password, or secrets."""
        def _view():
            # Normalize via validate so path casing / trim matches stored usernames
            name = engine.validate_username(username)
            p = engine.portfolio(name)
            trades = engine.trades(name, limit=100)
            return {
                "username": p["username"],
                "base_currency": p.get("base_currency"),
                "total": p["total"],
                "accounts": p["accounts"],
                "positions": p["positions"],
                "trades": trades,
            }
        return guard(_view)

    # ------------------------------------------------------------- 理財戰士 (Finance Fighter)
    class FighterMatchIn(BaseModel):
        opponent_username: str

    class FighterResultIn(BaseModel):
        mode: str  # ai | classmate
        opponent_username: str
        winner: str  # player | opponent | draw
        player_kos: int = 0
        opponent_kos: int = 0
        player_stats: Optional[dict] = None
        opponent_stats: Optional[dict] = None
        difficulty: Optional[str] = None

    @app.get("/api/fighter/stats")
    def fighter_stats(user=Depends(current_user)):
        """Own fighter ATK/DEF/SPD from current holdings market value."""
        pf = guard(engine.portfolio, user["username"])
        return compute_fighter_stats(pf)

    @app.get("/api/fighter/ai")
    def fighter_ai(difficulty: str = Query("normal"), mirror: int = Query(1),
                   user=Depends(current_user)):
        """Practice AI stats. mirror=1 uses a scaled copy of the player's stats."""
        pf = guard(engine.portfolio, user["username"])
        me = compute_fighter_stats(pf)
        return ai_stats(difficulty, mirror=me if mirror else None)

    @app.post("/api/fighter/match")
    def fighter_match(body: FighterMatchIn, user=Depends(current_user)):
        """Snapshot both players' live portfolio-derived stats for a classmate 1v1."""
        opp = (body.opponent_username or "").strip()
        if not opp:
            raise HTTPException(400, "請輸入同學用戶名")
        if opp.lower() == user["username"].lower():
            raise HTTPException(400, "唔可以同自己對戰")
        try:
            pf_me = engine.portfolio(user["username"])
            pf_opp = engine.portfolio(opp)
        except TradingError as e:
            raise HTTPException(400, str(e))
        return {
            "player": compute_fighter_stats(pf_me),
            "opponent": compute_fighter_stats(pf_opp),
            "mode": "classmate",
        }

    @app.post("/api/fighter/result")
    def fighter_result(body: FighterResultIn, user=Depends(current_user)):
        """Record a finished match (optional history)."""
        mode = (body.mode or "").lower()
        if mode not in ("ai", "classmate", "online"):
            raise HTTPException(400, "mode 必須係 ai / classmate / online")
        winner = (body.winner or "").lower()
        if winner not in ("player", "opponent", "draw"):
            raise HTTPException(400, "winner 必須係 player / opponent / draw")
        opp = (body.opponent_username or "").strip() or ("AI" if mode == "ai" else "")
        if not opp:
            raise HTTPException(400, "缺少對手名稱")
        rec = engine.record_fighter_match(
            mode, user["username"], opp, winner,
            body.player_kos, body.opponent_kos,
            body.player_stats, body.opponent_stats)
        return {"ok": True, **rec}

    @app.get("/api/fighter/history")
    def fighter_history(user=Depends(current_user)):
        return {"rows": engine.recent_fighter_matches(user["username"])}

    @app.get("/api/fighter/rooms/public")
    def fighter_public_rooms(user=Depends(current_user)):
        """List joinable public lobbies (waiting, not full). Auth required."""
        return {"rooms": app.state.rooms.list_public()}

    # ------------------------------------------------------------- 聯機房間 (WebSocket)
    @app.websocket("/api/fighter/room/ws")
    async def fighter_room_ws(websocket: WebSocket):
        """Single-socket lobby: create / join / ready / start / leave.

        Matches static/fighter.js RoomNet. Session cookie required.
        """
        user = auth.session_user(websocket.cookies.get(cookie_name))
        if not user:
            await websocket.close(code=4401)
            return
        await websocket.accept()
        username = user["username"]
        room_code = None
        rooms = websocket.app.state.rooms

        async def _err(message: str):
            try:
                await websocket.send_json({"type": "error", "message": message})
            except Exception:
                pass

        async def _start_match(room):
            """Snapshot live stats and send personalized start to each seat."""
            names = list(room.players.keys())
            if len(names) != 2:
                await _err("需要兩位玩家先開戰")
                return
            try:
                stats_by = {
                    n: public_fighter(compute_fighter_stats(engine.portfolio(n)))
                    for n in names
                }
            except TradingError as e:
                await _err(str(e))
                return
            rooms.mark_fighting(room, room.map_id)
            for n in names:
                opp = next(x for x in names if x != n)
                await rooms.send_json(room, n, {
                    "type": "start",
                    "player": stats_by[n],
                    "opponent": stats_by[opp],
                    "mapId": room.map_id,
                    "map_id": room.map_id,
                    "code": room.room_code,
                    "room_code": room.room_code,
                    "role": "host" if n == room.host else "guest",
                    "mode": "online",
                })

        try:
            while True:
                raw = await websocket.receive_json()
                if not isinstance(raw, dict):
                    await _err("無效訊息")
                    continue
                typ = (raw.get("type") or raw.get("event") or "").strip().lower()

                try:
                    if typ == "create":
                        map_id = raw.get("mapId") or raw.get("map_id")
                        is_public = bool(raw.get("public", False))
                        if room_code:
                            left = rooms.leave(room_code, username)
                            if left:
                                await rooms.broadcast_views(left, "room")
                        room = rooms.create(username, map_id=map_id, public=is_public)
                        room_code = room.room_code
                        rooms.attach_ws(room, username, websocket)
                        await websocket.send_json(room.client_view(username))

                    elif typ == "list":
                        await websocket.send_json({
                            "type": "rooms",
                            "rooms": rooms.list_public(),
                        })

                    elif typ == "join":
                        code = (raw.get("code") or raw.get("room_code") or "").strip().upper()
                        if not code:
                            await _err("請輸入房間碼")
                            continue
                        if room_code and room_code != code:
                            left = rooms.leave(room_code, username)
                            if left:
                                await rooms.broadcast_views(left, "room")
                        room = rooms.join(code, username)
                        room_code = room.room_code
                        rooms.attach_ws(room, username, websocket)
                        await rooms.broadcast_views(room, "room")

                    elif typ == "ready":
                        if not room_code:
                            await _err("你仲未加入房間")
                            continue
                        ready_flag = raw.get("ready")
                        if ready_flag is None:
                            ready_flag = True
                        room = rooms.set_ready(room_code, username, bool(ready_flag))
                        await rooms.broadcast_views(room, "ready")
                        # Both ready → auto-start (lobby has no Start button).
                        if room.both_ready() and room.status == "ready":
                            await _start_match(room)

                    elif typ == "unready":
                        if not room_code:
                            await _err("你仲未加入房間")
                            continue
                        room = rooms.set_ready(room_code, username, False)
                        await rooms.broadcast_views(room, "ready")

                    elif typ == "start":
                        if not room_code:
                            await _err("你仲未加入房間")
                            continue
                        room = rooms.get(room_code)
                        if not room or username not in room.players:
                            await _err("你唔喺呢個房間")
                            continue
                        if username != room.host:
                            await _err("只有房主可以開戰")
                            continue
                        if not room.both_ready():
                            await _err("雙方都要準備就緒先開戰")
                            continue
                        map_id = raw.get("mapId") or raw.get("map_id")
                        if map_id:
                            room.map_id = map_id
                        await _start_match(room)

                    elif typ == "leave":
                        if room_code:
                            left = rooms.leave(room_code, username)
                            room_code = None
                            if left:
                                await rooms.broadcast_views(left, "room")
                        try:
                            await websocket.send_json({"type": "room", "status": "closed", "code": None})
                        except Exception:
                            pass

                    elif typ == "ping":
                        await websocket.send_json({"type": "pong"})

                    elif typ == "input":
                        # Relay local key state to the other seat during fighting.
                        # Ignored if not in a fighting room (no error noise).
                        if not room_code:
                            continue
                        room = rooms.get(room_code)
                        if (
                            not room
                            or username not in room.players
                            or room.status != STATUS_FIGHTING
                        ):
                            continue
                        peer = next((n for n in room.players if n != username), None)
                        if peer is None:
                            continue
                        raw_keys = raw.get("keys")
                        if isinstance(raw_keys, dict):
                            keys = {str(k): bool(v) for k, v in raw_keys.items()}
                        else:
                            keys = {}
                        payload = {
                            "type": "peer_input",
                            "from": username,
                            "seq": raw.get("seq"),
                            "keys": keys,
                        }
                        await rooms.send_json(room, peer, payload)
                        room.touch()

                    else:
                        await _err(f"未知事件: {typ or '?'}")

                except LookupError as e:
                    await _err(str(e))
                except ValueError as e:
                    await _err(str(e))
                except PermissionError as e:
                    await _err(str(e))
                except RuntimeError as e:
                    await _err(str(e))
                except TradingError as e:
                    await _err(str(e))

        except WebSocketDisconnect:
            pass
        except Exception:
            log.exception("fighter room ws error user=%s", username)
        finally:
            if room_code:
                room = rooms.get(room_code)
                if room and username in room.players:
                    rooms.detach_ws(room, username, websocket)
                    # Drop seat if no sockets left (tab closed).
                    player = room.players.get(username)
                    if player is not None and not player.websockets:
                        left = rooms.leave(room_code, username)
                        if left:
                            try:
                                await rooms.broadcast_views(left, "room")
                            except Exception:
                                pass

    # ------------------------------------------------------------- pages
    def logged_in(request):
        return auth.session_user(request.cookies.get(cookie_name)) is not None

    @app.get("/")
    @app.get("/leaderboard")
    def index(request: Request):
        if not logged_in(request):
            return RedirectResponse("/login", status_code=303)
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/fighter")
    def fighter_page(request: Request):
        if not logged_in(request):
            return RedirectResponse("/login", status_code=303)
        return FileResponse(STATIC / "fighter.html", headers={"Cache-Control": "no-store"})

    @app.get("/admin")
    def admin_page():
        """Admin privacy wipe UI. 404 when ADMIN_API_KEY unset; else serve page (key pasted in UI)."""
        if not (os.environ.get("ADMIN_API_KEY") or "").strip():
            raise HTTPException(status_code=404, detail="Not Found")
        return FileResponse(
            STATIC / "admin.html",
            headers={
                "Cache-Control": "no-store",
                "X-Robots-Tag": "noindex, nofollow",
            },
        )

    @app.get("/login")
    @app.get("/register")
    def login_page(request: Request):
        if logged_in(request):
            return RedirectResponse("/", status_code=303)
        return FileResponse(STATIC / "login.html", headers={"Cache-Control": "no-store"})

    @app.get("/forgot")
    def forgot_page():
        return FileResponse(STATIC / "forgot.html", headers={"Cache-Control": "no-store"})

    @app.get("/reset")
    def reset_page():
        return FileResponse(STATIC / "reset.html", headers={"Cache-Control": "no-store"})

    OAUTH_COOKIE = "sim_oauth_state"

    @app.get("/auth/google/start")
    def google_start():
        if not google.enabled:
            raise HTTPException(400, "未設定 Google 登入（GOOGLE_CLIENT_ID 未設定）")
        state = auth.begin_oauth()
        resp = RedirectResponse(google.authorization_url(state), status_code=302)
        if cookie_name == "__session":
            resp.set_cookie("__session", f"oauth:{state}", max_age=OAUTH_STATE_TTL, httponly=True,
                            samesite="lax", secure=cookie_secure, path="/")
        else:
            resp.set_cookie(OAUTH_COOKIE, state, max_age=OAUTH_STATE_TTL, httponly=True, samesite="lax",
                            secure=cookie_secure, path="/")
        return resp

    @app.get("/auth/google/callback")
    def google_callback(request: Request, code: Optional[str] = None, state: Optional[str] = None,
                        error: Optional[str] = None):
        if not google.enabled:
            raise HTTPException(400, "未設定 Google 登入（GOOGLE_CLIENT_ID 未設定）")
        if error:
            raise HTTPException(400, "Google 登入已取消或失敗")
        cookie_state = request.cookies.get(OAUTH_COOKIE)
        if not cookie_state and cookie_name == "__session":
            raw_sess = request.cookies.get("__session") or ""
            if raw_sess.startswith("oauth:"):
                cookie_state = raw_sess[6:]
        user = guard(auth.login_with_google, code, state, cookie_state, google)
        resp = RedirectResponse("/", status_code=303)
        set_session_cookie(resp, auth.create_session(user["id"]))
        if cookie_name != "__session":
            resp.delete_cookie(OAUTH_COOKIE, path="/", httponly=True, samesite="lax", secure=cookie_secure)
        schedule_gcs_sync(db_path)
        return resp

    @app.middleware("http")
    async def fighter_assets_no_cache(request: Request, call_next):
        """Avoid stale fighter.js showing blue/red rectangles after sprite deploys."""
        response = await call_next(request)
        path = request.url.path or ""
        if path.startswith("/static/fighter") or path in ("/static/fighter.js", "/static/fighter.css", "/static/fighter.html"):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response


    # ------------------------------------------------------------- curriculum / boost (Week 1+)
    class CurriculumSubmitIn(BaseModel):
        answers: dict

    @app.get("/api/curriculum/week/current")
    def curriculum_week_current(user=Depends(current_user)):
        """Active module: lesson + universe + random-draw MC (answers stripped) + user status."""
        def _cur():
            mc = load_mc(CURRENT_WEEK_ID)
            drawn = draw_questions(mc)
            draw_count = int(mc.get("drawCount") or 7)
            return {
                # weekId is an internal compliance/boost key — not a user-facing "Week 1" label
                "weekId": mc.get("weekId") or CURRENT_WEEK_ID,
                "title": public_title(mc),
                "lesson": load_lesson_markdown(CURRENT_WEEK_ID),
                "lessonPath": lesson_path_rel(CURRENT_WEEK_ID),
                "universe": list(mc.get("universe") or []),
                "passScore": int(mc.get("passScore") or 5),
                "total": draw_count,
                "drawCount": draw_count,
                "mode": mc.get("mode") or "random",
                "questions": public_questions(drawn),
                "compliance": mc.get("compliance") or {},
                "userStatus": engine.curriculum_user_status(user["username"], CURRENT_WEEK_ID),
            }
        return guard(_cur)

    @app.post("/api/curriculum/week/{week_id}/submit")
    def curriculum_submit(week_id: str, body: CurriculumSubmitIn, user=Depends(current_user)):
        return guard(engine.submit_curriculum_answers, user["username"], week_id, body.answers or {})

    @app.get("/api/curriculum/week/{week_id}/leaderboard")
    def curriculum_week_leaderboard(week_id: str, user=Depends(current_user)):
        return guard(engine.curriculum_leaderboard, week_id)

    @app.get("/api/portfolio/compliance")
    def portfolio_compliance(user=Depends(current_user)):
        return guard(engine.portfolio_compliance, user["username"])

    @app.post("/api/boost/apply")
    def boost_apply(user=Depends(current_user)):
        """One-shot: credit 1% of total equity (USD cash) if MC passed + P1 + held ≥7 days."""
        return guard(engine.apply_curriculum_boost, user["username"])

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
