"""Model Context Protocol (MCP) JSON-RPC 2.0 server & unified capability registry for sim-trading.

Exposes:
- Standard MCP HTTP endpoint (`POST /mcp`) supporting:
  - `initialize`
  - `tools/list` (returns tool schemas annotated with `auth_required`)
  - `tools/call` (enforces authentication boundaries and returns structured `AUTH_REQUIRED` errors)
  - `resources/list` & `resources/read` (`sim://capabilities`, `sim://market/indices`, `sim://account/portfolio`)
- Shared `describe_capabilities_for_prompt(authenticated)` so the built-in Evelyn AI Agent
  automatically discovers what it can and CANNOT do on the current page (guest vs logged-in).
"""
from __future__ import annotations

import json
from typing import Any

from .ai_agent import (
    OPENAI_REGISTER_TOOLS,
    OPENAI_TRADING_TOOLS,
    _execute_tool,
    fetch_us_indices,
)
from .cloud_store import get_recent_chat_turns
from .engine import Engine

MCP_PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "sim-trading-mcp", "version": "1.0.0"}

# Tools available without login (guest / registration desk)
PUBLIC_TOOL_NAMES = {
    "prefill_registration",
    "get_stock_quote",
    "get_market_indices",
    "get_stock_news",
    "change_advisor_avatar",
}

# Tools that strictly require a registered & logged-in account
AUTH_REQUIRED_TOOL_NAMES = {
    "place_us_order",
    "sell_all_positions",
    "get_portfolio_summary",
    "get_pending_orders",
    "cancel_pending_orders",
    "inspect_user_textbook",
    "submit_generator_prompt",
    "get_user_story_context",
}

STORY_CONTEXT_TOOL = {
    "type": "function",
    "function": {
        "name": "get_user_story_context",
        "description": "獲取用戶最近的完整投資故事素材（包含買賣交易紀錄、當前持倉盈虧、以及與 AI 顧問的歷史對話內容），專為後續 AI 漫畫生成與覆盤分析提供上下文。",
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "最多拉取最近幾次對話與交易，預設 10（僅保留最近 10 次對話，不包含更早紀錄）"},
            },
        },
    },
}


def build_user_story_context(engine: Engine, username: str, limit: int = 10) -> dict[str, Any]:
    """Assemble structured portfolio + recent trades + latest `limit` AI conversation turns for comic generation / review."""
    pf = engine.portfolio(username)
    chats, chat_turns, excluded_cutoff_ts = get_recent_chat_turns(engine.db, username, max_turns=limit)
    raw_trades = engine.trades(username) or []
    if excluded_cutoff_ts is not None:
        raw_trades = [t for t in raw_trades if float(t.get("executed_at") or 0) > excluded_cutoff_ts]
    trades = raw_trades[:limit]
    return {
        "ok": True,
        "username": username,
        "total": pf.get("total"),
        "positions": pf.get("positions") or [],
        "recent_trades": trades,
        "recent_conversations": chats,
        "recent_turn_count": len(chat_turns),
        "excluded_before_ts": excluded_cutoff_ts,
    }


def list_mcp_tools(authenticated: bool | None = None) -> list[dict[str, Any]]:
    """Return all MCP tool definitions with inputSchema and auth_required metadata."""
    seen: set[str] = set()
    merged: list[dict[str, Any]] = []
    for raw in (*OPENAI_REGISTER_TOOLS, *OPENAI_TRADING_TOOLS, STORY_CONTEXT_TOOL):
        fn = raw["function"]
        name = fn["name"]
        if name in seen:
            continue
        seen.add(name)
        req_auth = name in AUTH_REQUIRED_TOOL_NAMES
        if authenticated is False and req_auth:
            # Still listed when authenticated is None (full catalog); filtered only if explicitly requested
            pass
        merged.append({
            "name": name,
            "description": fn["description"],
            "inputSchema": fn.get("parameters") or {"type": "object", "properties": {}},
            "annotations": {
                "authRequired": req_auth,
                "availableNow": (not req_auth) or bool(authenticated),
            },
        })
    return merged


def describe_capabilities_for_prompt(authenticated: bool) -> str:
    """Generate a concise capability & permission summary from the MCP registry for the AI prompt."""
    tools = list_mcp_tools(authenticated=authenticated)
    allowed = [t["name"] for t in tools if t["annotations"]["availableNow"]]
    locked = [t["name"] for t in tools if not t["annotations"]["availableNow"]]
    if not authenticated:
        return (
            f"【MCP 權限狀態：未註冊/未登入訪客】"
            f"目前可用工具：{', '.join(allowed)}。"
            f"已鎖定（需先註冊登入才可用）：{', '.join(locked)}。"
            "嚴格規則：用戶尚未註冊開戶，絕對不可以主動詢問「要不要立即下單」或假裝幫用戶買賣股票！"
            "只要用戶說要買股、賣股或立即下單，必須先禮貌告知「您目前還沒有註冊開戶，我暫時無法幫您下單」，"
            "並引導用戶在右側填寫電郵與密碼註冊（或主動提議幫他預填註冊表單）。"
        )
    return (
        f"【MCP 權限狀態：已登入交易帳戶】"
        f"已解鎖全部交易與查詢工具：{', '.join(allowed)}。"
    )


def call_mcp_tool(
    name: str,
    arguments: dict[str, Any] | None,
    *,
    engine: Engine,
    feed: Any,
    username: str | None,
) -> dict[str, Any]:
    """Execute a tool through MCP with strict authentication boundary enforcement."""
    args = arguments or {}
    if name in AUTH_REQUIRED_TOOL_NAMES and not username:
        return {
            "ok": False,
            "code": "AUTH_REQUIRED",
            "error": "用戶尚未註冊登入，無法執行交易或查詢持倉。請先完成註冊開戶！",
        }
    if name == "prefill_registration":
        u = str(args.get("username") or "Alex_HKU").strip()
        em = str(args.get("email") or f"{u.lower()}@connect.hku.hk").strip()
        return {"ok": True, "prefilled": {"username": u, "email": em}}
    if name == "get_user_story_context" and username:
        lim = max(1, min(50, int(args.get("limit") or 15)))
        return build_user_story_context(engine, username, limit=lim)
    out, updated = _execute_tool(name, args, engine if username else None, feed, username)
    if isinstance(out, dict):
        out.setdefault("portfolio_updated", updated)
    return out


def handle_mcp_rpc(
    payload: dict[str, Any],
    *,
    engine: Engine,
    feed: Any,
    username: str | None,
) -> dict[str, Any]:
    """Handle a single MCP JSON-RPC 2.0 request over HTTP (`POST /mcp`)."""
    req_id = payload.get("id")
    method = str(payload.get("method") or "")
    params = payload.get("params") or {}
    authed = bool(username)

    def _ok(result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def _err(code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    if method == "initialize":
        return _ok({
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "serverInfo": SERVER_INFO,
            "capabilities": {
                "tools": {"listChanged": False},
                "resources": {"subscribe": False, "listChanged": False},
            },
        })

    if method == "notifications/initialized":
        return _ok({})

    if method == "tools/list":
        return _ok({"tools": list_mcp_tools(authenticated=authed)})

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        tool_args = params.get("arguments") or {}
        if not tool_name:
            return _err(-32602, "Missing tool name")
        out = call_mcp_tool(tool_name, tool_args, engine=engine, feed=feed, username=username)
        is_err = not bool(out.get("ok", True)) or out.get("code") == "AUTH_REQUIRED"
        return _ok({
            "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}],
            "isError": is_err,
            "structuredContent": out,
        })

    if method == "resources/list":
        resources = [
            {
                "uri": "sim://capabilities",
                "name": "Current User Capabilities",
                "description": "Whether the user is logged in, and which trading/info tools are unlocked.",
                "mimeType": "application/json",
            },
            {
                "uri": "sim://market/indices",
                "name": "US Market Indices",
                "description": "Live S&P 500 (^GSPC) and NASDAQ (^IXIC) quotes.",
                "mimeType": "application/json",
            },
        ]
        if authed:
            resources.append({
                "uri": "sim://account/portfolio",
                "name": "User Portfolio",
                "description": "Current cash, equity, positions, and unrealized PnL.",
                "mimeType": "application/json",
            })
            resources.append({
                "uri": "sim://account/story",
                "name": "User Trading & Chat Story Context",
                "description": "Recent trades, portfolio PnL, and AI chat history for comic generation.",
                "mimeType": "application/json",
            })
            resources.append({
                "uri": "sim://account/textbook",
                "name": "User Current AI Textbook & Generator Brief",
                "description": "Current AI manga textbook pages, PPT slides, quiz performance, and active generator prompt brief.",
                "mimeType": "application/json",
            })
        return _ok({"resources": resources})

    if method == "resources/read":
        uri = str(params.get("uri") or "")
        if uri == "sim://capabilities":
            data = {
                "authenticated": authed,
                "username": username,
                "tools": [t["name"] for t in list_mcp_tools(authenticated=authed) if t["annotations"]["availableNow"]],
                "locked_tools": [t["name"] for t in list_mcp_tools(authenticated=authed) if not t["annotations"]["availableNow"]],
            }
        elif uri == "sim://market/indices":
            data = {"indices": fetch_us_indices(feed)}
        elif uri == "sim://account/portfolio":
            if not authed:
                return _err(-32001, "AUTH_REQUIRED: 請先註冊登入以讀取帳戶持倉")
            data = engine.portfolio(username)
        elif uri == "sim://account/story":
            if not authed:
                return _err(-32001, "AUTH_REQUIRED: 請先註冊登入以讀取交易與對話故事素材")
            data = build_user_story_context(engine, username)
        elif uri == "sim://account/textbook":
            if not authed:
                return _err(-32001, "AUTH_REQUIRED: 請先註冊登入以讀取當前教材與生成提示詞")
            from .ai_lessons import get_textbook_inspection_bundle
            data = get_textbook_inspection_bundle(engine.db, username)
        else:
            return _err(-32602, f"Unknown resource URI: {uri}")
        return _ok({
            "contents": [{
                "uri": uri,
                "mimeType": "application/json",
                "text": json.dumps(data, ensure_ascii=False),
            }]
        })

    return _err(-32601, f"Method not found: {method}")
