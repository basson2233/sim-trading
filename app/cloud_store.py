"""Cloud persistence & AI story timeline store for sim-trading.

Combines:
1. Local SQLite `ai_messages` table (persists every user <-> Evelyn conversation turn alongside trades).
2. Google Cloud Storage (GCS) sync for `sim_trading.db` so Cloud Run container restarts/redeploys never lose data.
3. Firebase Cloud Firestore real-time mirror (`users/{username}/chat_logs` & `users/{username}/trade_events`)
   so you can browse every user's trades and conversations live in Firebase Console and feed them directly
   to the upcoming AI Comic Generator.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests

from .ai_agent import _get_gcp_access_token

log = logging.getLogger("sim-trading")


def get_gcs_bucket() -> str:
    return (os.environ.get("GCS_DATA_BUCKET") or "").strip()


def get_firestore_project() -> str:
    return (os.environ.get("FIRESTORE_PROJECT") or "").strip()


# ---------------------------------------------------------------------------
# 1. GCS SQLite Persistence (download on boot, debounced upload after writes)
# ---------------------------------------------------------------------------
_sync_lock = threading.Lock()
_sync_timer: threading.Timer | None = None
_DB_OBJECT = "sim_trading.db"


def download_sqlite_from_gcs(db_path: str) -> bool:
    """Restore SQLite database from GCS bucket on Cloud Run startup if present."""
    bucket = get_gcs_bucket()
    if not bucket or db_path == ":memory:":
        return False
    token = _get_gcp_access_token()
    if not token:
        return False
    url = f"https://storage.googleapis.com/storage/v1/b/{quote(bucket, safe='')}/o/{quote(_DB_OBJECT, safe='')}?alt=media"
    try:
        resp = requests.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=15)
        if resp.status_code == 200 and resp.content:
            p = Path(db_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".db.tmp")
            tmp.write_bytes(resp.content)
            tmp.replace(p)
            log.info("Restored SQLite DB from gs://%s/%s (%d bytes)", bucket, _DB_OBJECT, len(resp.content))
            return True
        if resp.status_code != 404:
            log.warning("GCS restore HTTP %s: %s", resp.status_code, (resp.text or "")[:200])
    except Exception as exc:
        log.warning("GCS restore failed: %s", exc)
    return False


def upload_sqlite_to_gcs(db_path: str) -> bool:
    """Safely snapshot SQLite DB (using sqlite3 backup API) and upload to GCS."""
    bucket = get_gcs_bucket()
    if not bucket or db_path == ":memory:":
        return False
    src_path = Path(db_path)
    if not src_path.exists():
        return False
    token = _get_gcp_access_token()
    if not token:
        return False
    snap_path = src_path.with_suffix(".db.snap")
    try:
        src_conn = sqlite3.connect(str(src_path), timeout=10)
        dst_conn = sqlite3.connect(str(snap_path), timeout=10)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
        data = snap_path.read_bytes()
        url = (
            f"https://storage.googleapis.com/upload/storage/v1/b/{quote(bucket, safe='')}/o"
            f"?uploadType=media&name={quote(_DB_OBJECT, safe='')}"
        )
        resp = requests.post(
            url,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/octet-stream"},
            data=data,
            timeout=20,
        )
        if resp.status_code == 200:
            return True
        log.warning("GCS upload HTTP %s: %s", resp.status_code, (resp.text or "")[:200])
    except Exception as exc:
        log.warning("GCS upload failed: %s", exc)
    finally:
        try:
            snap_path.unlink(missing_ok=True)
        except Exception:
            pass
    return False


def schedule_gcs_sync(db_path: str, delay_sec: float = 1.5) -> None:
    """Debounced async backup of SQLite to GCS after any mutating write."""
    global _sync_timer
    if not get_gcs_bucket() or db_path == ":memory:":
        return
    with _sync_lock:
        if _sync_timer is not None:
            _sync_timer.cancel()
        _sync_timer = threading.Timer(delay_sec, upload_sqlite_to_gcs, args=(db_path,))
        _sync_timer.daemon = True
        _sync_timer.start()


# ---------------------------------------------------------------------------
# 2. SQLite Chat Log Table (for local & cloud AI memory + Comic Generator)
# ---------------------------------------------------------------------------
def ensure_chat_schema(db: Any) -> None:
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS ai_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            ai_mode TEXT DEFAULT '',
            tools_used TEXT DEFAULT '',
            is_risk_warning INTEGER DEFAULT 0,
            created_at TEXT NOT NULL
        )
        """
    )
    db.execute("CREATE INDEX IF NOT EXISTS idx_ai_messages_user ON ai_messages(username, id)")


def save_chat_turn(
    db: Any,
    *,
    username: str,
    user_text: str,
    assistant_text: str,
    ai_mode: str = "",
    tools_used: list[str] | None = None,
    is_risk_warning: bool = False,
) -> None:
    ensure_chat_schema(db)
    now = datetime.now(timezone.utc).isoformat()
    tools_str = ",".join(tools_used or [])
    db.execute(
        "INSERT INTO ai_messages(username, role, content, ai_mode, tools_used, is_risk_warning, created_at) VALUES (?,?,?,?,?,?,?)",
        (username, "user", user_text, "", "", 0, now),
    )
    db.execute(
        "INSERT INTO ai_messages(username, role, content, ai_mode, tools_used, is_risk_warning, created_at) VALUES (?,?,?,?,?,?,?)",
        (username, "assistant", assistant_text, ai_mode, tools_str, 1 if is_risk_warning else 0, now),
    )

    # Mirror asynchronously to Firebase Firestore if configured
    if get_firestore_project():
        threading.Thread(
            target=_mirror_chat_to_firestore,
            kwargs={
                "username": username,
                "user_text": user_text,
                "assistant_text": assistant_text,
                "ai_mode": ai_mode,
                "tools_used": tools_used or [],
                "is_risk_warning": is_risk_warning,
                "created_at": now,
            },
            daemon=True,
        ).start()


def get_recent_chat_history(db: Any, username: str, limit: int = 20) -> list[dict[str, Any]]:
    ensure_chat_schema(db)
    rows = list(db.execute(
        "SELECT id, role, content, ai_mode, tools_used, is_risk_warning, created_at FROM ai_messages "
        "WHERE username = ? ORDER BY id DESC LIMIT ?",
        (username, limit),
    ).fetchall())
    rows.reverse()
    return [
        {
            "id": r[0],
            "role": r[1],
            "text": r[2],
            "ai_mode": r[3],
            "tools_used": [t for t in (r[4] or "").split(",") if t],
            "is_risk_warning": bool(r[5]),
            "created_at": r[6],
        }
        for r in rows
    ]


def group_recent_chat_turns(
    messages: list[dict[str, Any]],
    max_turns: int = 10,
) -> tuple[list[list[dict[str, Any]]], float | None]:
    """Group chronological chat messages into conversation turns and keep only the latest `max_turns`.

    Returns ``(kept_turns, excluded_cutoff_ts)`` where ``excluded_cutoff_ts`` is the epoch timestamp
    of the most recent message excluded before the window (or ``None`` if no messages were excluded
    or timestamp parsing failed).
    """
    if max_turns <= 0:
        return [], None

    turns: list[list[dict[str, Any]]] = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role == "user":
            turns.append([m])
        elif role == "assistant":
            if turns and len(turns[-1]) == 1 and turns[-1][0].get("role") == "user":
                turns[-1].append(m)
            else:
                turns.append([m])
        else:
            turns.append([m])

    if len(turns) <= max_turns:
        return turns, None

    excluded = turns[:-max_turns]
    kept = turns[-max_turns:]
    excluded_cutoff_ts: float | None = None
    last_excluded = excluded[-1][-1] if excluded and excluded[-1] else None
    if isinstance(last_excluded, dict) and last_excluded.get("created_at"):
        try:
            excluded_cutoff_ts = datetime.fromisoformat(str(last_excluded["created_at"])).timestamp()
        except Exception:  # noqa: BLE001
            excluded_cutoff_ts = None
    return kept, excluded_cutoff_ts


def get_recent_chat_turns(
    db: Any,
    username: str,
    max_turns: int = 10,
) -> tuple[list[dict[str, Any]], list[list[dict[str, Any]]], float | None]:
    """Fetch only the latest `max_turns` conversation turns (flattened messages, grouped turns, cutoff ts)."""
    raw = get_recent_chat_history(db, username, limit=max(max_turns * 3, 40))
    turns, cutoff_ts = group_recent_chat_turns(raw, max_turns=max_turns)
    flat = [m for t in turns for m in t]
    return flat, turns, cutoff_ts


def delete_chat_messages(db: Any, username: str, message_ids: list[int]) -> int:
    """Delete specific chat message IDs belonging strictly to `username`."""
    ensure_chat_schema(db)
    clean_ids = [int(x) for x in message_ids if isinstance(x, (int, str)) and str(x).isdigit()]
    if not clean_ids:
        return 0
    placeholders = ",".join("?" for _ in clean_ids)
    before = db.execute("SELECT COUNT(*) FROM ai_messages WHERE username = ?", (username,)).fetchone()[0]
    db.execute(
        f"DELETE FROM ai_messages WHERE username = ? AND id IN ({placeholders})",
        (username, *clean_ids),
    )
    after = db.execute("SELECT COUNT(*) FROM ai_messages WHERE username = ?", (username,)).fetchone()[0]
    return max(0, int(before) - int(after))


def clear_user_chat_history(db: Any, username: str) -> int:
    """Delete all saved AI chat messages for `username`."""
    ensure_chat_schema(db)
    before = db.execute("SELECT COUNT(*) FROM ai_messages WHERE username = ?", (username,)).fetchone()[0]
    db.execute("DELETE FROM ai_messages WHERE username = ?", (username,))
    return int(before)


# ---------------------------------------------------------------------------
# 3. Firebase Cloud Firestore Real-Time Mirror (REST API via Cloud Run ADC)
# ---------------------------------------------------------------------------
def _fs_val(v: Any) -> dict[str, Any]:
    if isinstance(v, bool):
        return {"booleanValue": v}
    if isinstance(v, int):
        return {"integerValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    if isinstance(v, list):
        return {"arrayValue": {"values": [_fs_val(x) for x in v]}}
    return {"stringValue": str(v if v is not None else "")}


def _firestore_add_doc(collection_path: str, fields: dict[str, Any]) -> bool:
    project = get_firestore_project()
    if not project:
        return False
    token = _get_gcp_access_token()
    if not token:
        return False
    url = f"https://firestore.googleapis.com/v1/projects/{project}/databases/(default)/documents/{collection_path}"
    body = {"fields": {k: _fs_val(v) for k, v in fields.items()}}
    try:
        resp = requests.post(
            url,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json=body,
            timeout=10,
        )
        if resp.status_code in (200, 201):
            return True
        log.warning("Firestore write %s HTTP %s: %s", collection_path, resp.status_code, (resp.text or "")[:200])
    except Exception as exc:
        log.warning("Firestore write failed: %s", exc)
    return False


def _mirror_chat_to_firestore(
    *,
    username: str,
    user_text: str,
    assistant_text: str,
    ai_mode: str,
    tools_used: list[str],
    is_risk_warning: bool,
    created_at: str,
) -> None:
    safe_user = quote(username, safe="")
    _firestore_add_doc(
        f"users/{safe_user}/chat_logs",
        {
            "username": username,
            "user_message": user_text,
            "assistant_reply": assistant_text,
            "ai_mode": ai_mode,
            "tools_used": tools_used,
            "is_risk_warning": is_risk_warning,
            "created_at": created_at,
        },
    )


def mirror_trade_to_firestore(username: str, order_or_trade: dict[str, Any]) -> None:
    """Async mirror a trade/order event into Firestore `users/{username}/trade_events`."""
    if not get_firestore_project():
        return
    safe_user = quote(username, safe="")
    payload = {
        "username": username,
        "symbol": order_or_trade.get("symbol", ""),
        "side": order_or_trade.get("side", ""),
        "qty": float(order_or_trade.get("qty") or 0),
        "price": float(order_or_trade.get("fill_price") or order_or_trade.get("price") or 0),
        "status": order_or_trade.get("status", "FILLED"),
        "reason": order_or_trade.get("reason") or "",
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    threading.Thread(
        target=_firestore_add_doc,
        args=(f"users/{safe_user}/trade_events", payload),
        daemon=True,
    ).start()
