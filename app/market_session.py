"""US equity market session clock (America/New_York).

Sessions (half-open intervals in Eastern Time):
  PRE       04:00–09:30  (Mon–Fri)
  RTH       09:30–16:00  (Mon–Fri regular trading hours)
  AFTER     16:00–20:00  (Mon–Fri)
  OVERNIGHT 20:00–04:00  (Sun 20:00 through Fri 04:00)
  CLOSED    Fri 20:00 – Sun 20:00 (weekend)
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, time
from typing import Optional
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

SESSION_PRE = "PRE"
SESSION_RTH = "RTH"
SESSION_AFTER = "AFTER"
SESSION_OVERNIGHT = "OVERNIGHT"
SESSION_CLOSED = "CLOSED"
SESSIONS = (SESSION_PRE, SESSION_RTH, SESSION_AFTER, SESSION_OVERNIGHT, SESSION_CLOSED)

# Half-open [start, end)
_PRE_START = time(4, 0)
_RTH_START = time(9, 30)
_AFTER_START = time(16, 0)
_AFTER_END = time(20, 0)


@dataclass(frozen=True)
class MarketSessionInfo:
    session: str
    exchange_tz: str
    server_time_et: str
    extended_hours_supported: bool
    overnight_supported: bool

    def to_dict(self) -> dict:
        return {
            "session": self.session,
            "exchange_tz": self.exchange_tz,
            "server_time_et": self.server_time_et,
            "extended_hours_supported": self.extended_hours_supported,
            "overnight_supported": self.overnight_supported,
        }


def now_et(when: Optional[datetime] = None) -> datetime:
    """Return `when` (or wall clock) as timezone-aware America/New_York."""
    if when is None:
        return datetime.now(ET)
    if when.tzinfo is None:
        return when.replace(tzinfo=ET)
    return when.astimezone(ET)


def session_at(when: Optional[datetime] = None) -> str:
    """Classify US equity session for a given moment (default: now).

    If ``SIM_FORCE_SESSION`` is set to PRE|RTH|AFTER|OVERNIGHT|CLOSED and ``when`` is
    omitted, return that value (used by unit tests so MARKET orders are stable).
    """
    if when is None:
        forced = (os.environ.get("SIM_FORCE_SESSION") or "").strip().upper()
        if forced in SESSIONS:
            return forced
    dt = now_et(when)
    wd = dt.weekday()  # Mon=0 .. Fri=4, Sat=5, Sun=6
    tod = time(dt.hour, dt.minute, dt.second, dt.microsecond)
    if wd == 5:  # Saturday
        return SESSION_CLOSED
    if wd == 6:  # Sunday: overnight opens at 20:00 ET
        return SESSION_OVERNIGHT if tod >= _AFTER_END else SESSION_CLOSED
    # Mon-Fri
    if tod < _PRE_START:
        return SESSION_OVERNIGHT
    if tod < _RTH_START:
        return SESSION_PRE
    if tod < _AFTER_START:
        return SESSION_RTH
    if tod < _AFTER_END:
        return SESSION_AFTER
    # After 20:00 on Friday -> weekend CLOSED; Mon-Thu -> OVERNIGHT
    return SESSION_CLOSED if wd == 4 else SESSION_OVERNIGHT


def is_extended(session: Optional[str] = None, when: Optional[datetime] = None) -> bool:
    s = session or session_at(when)
    return s in (SESSION_PRE, SESSION_AFTER, SESSION_OVERNIGHT)


def is_open_for_matching(session: Optional[str] = None, when: Optional[datetime] = None) -> bool:
    """True when resting limits may be matched (PRE / RTH / AFTER / OVERNIGHT)."""
    s = session or session_at(when)
    return s in (SESSION_PRE, SESSION_RTH, SESSION_AFTER, SESSION_OVERNIGHT)


def market_session_info(when: Optional[datetime] = None) -> MarketSessionInfo:
    dt = now_et(when)
    return MarketSessionInfo(
        session=session_at(dt),
        exchange_tz="America/New_York",
        server_time_et=dt.isoformat(timespec="seconds"),
        extended_hours_supported=True,
        overnight_supported=True,
    )


def allow_market_orders(session: Optional[str] = None, when: Optional[datetime] = None,
                        force_extended: bool = False) -> bool:
    """Market orders only during regular hours, and never when client asks for extended."""
    if force_extended:
        return False
    s = session or session_at(when)
    return s == SESSION_RTH
