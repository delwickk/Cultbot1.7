"""
Kalshi Culture Bot v5.3
Quality-gated picks, watchlist alerts, self-check /test with ETA, dedup errors & self-heal
"""

import os
import json
import asyncio
import logging
import re
import random
import math
import time
import hashlib
from collections import deque, Counter
from datetime import time as clock
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Tuple, Set, Optional
from pathlib import Path

import requests
from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes, MessageHandler, filters

load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
OWNER_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
OMDB_API_KEY = os.getenv("OMDB_API_KEY", "")
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL_MINUTES", "15"))

KALSHI_BASE = "https://external-api.kalshi.com/trade-api/v2"
KALSHI_BASE_FALLBACK = "https://api.elections.kalshi.com/trade-api/v2"
STATE_FILE = Path(os.getenv("STATE_FILE") or Path(__file__).with_name("bot_state.json"))
OLD_STATE_FILE = Path("/tmp/bot_state.json")

MEDIA_KEYWORDS = [
    "actor", "actress", "oscar", "academy", "award", "best actor", "best actress",
    "movie", "film", "box office", "rotten", "tomatometer", "rt score",
    "cover", "vogue", "premiere", "release", "hollywood", "celebrity",
    "grammy", "emmy", "golden globe", "critics", "sag", "best picture",
    "netflix", "disney", "marvel", "doomsday", "secret wars", "avengers",
    "harry", "potter", "perform", "star"
]

users: Dict[str, dict] = {}
price_history: Dict[str, List[Tuple[datetime, float]]] = {}
kalshi_status = "unknown"
last_alert_time: Dict[str, datetime] = {}
seen_tickers: Set[str] = set()
market_pool: Dict[str, dict] = {}
scored_alerts: List[dict] = []
learning_state: dict = {
    "strong_threshold": 55,
    "type_weights": {"short_hold": 1.0, "long_hold": 1.0, "scalp": 1.0},
    "upgrade_notified": False,
}
ticker_titles: Dict[str, str] = {}
ticker_first_seen: Dict[str, float] = {}
NEW_MARKET_WINDOW = 24 * 3600
discovery_offset = 0
alerts_today = 0
last_alert_day = None
user_alert_counts: Dict[str, List[datetime]] = {}
empty_scan_count = 0
MAX_POOL = 300
UPGRADE_GOAL = 50
LAUNCH_GOAL = 30
LAUNCH_HIT_RATE = 0.55
last_discovery_error = ""

import json as json_lib


class JsonFormatter(logging.Formatter):
    def format(self, record):
        log = {
            "time": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            log["error"] = self.formatException(record.exc_info)
        return json_lib.dumps(log)


handler = logging.StreamHandler()
handler.setFormatter(JsonFormatter())
logging.basicConfig(handlers=[handler], level=logging.INFO)
logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)

MIN_PICK_PRICE = float(os.getenv("MIN_PICK_PRICE", "0.08"))
MAX_PICK_PRICE = float(os.getenv("MAX_PICK_PRICE", "0.90"))
MAX_SPREAD = float(os.getenv("MAX_SPREAD", "0.05"))
MIN_VOLUME_24H = float(os.getenv("MIN_VOLUME_24H", "100"))
MIN_OPEN_INTEREST = float(os.getenv("MIN_OPEN_INTEREST", "250"))
MAX_DAYS_OUT = int(os.getenv("MAX_DAYS_OUT", "400"))
RELEASED_LONGSHOT = 0.20
RELEASED_TITLES = {"doomsday": "2026-12-18"}
WATCH_MOVE_POINTS = float(os.getenv("WATCH_MOVE_POINTS", "3"))
WATCH_INTERVAL_MINUTES = int(os.getenv("WATCH_INTERVAL_MINUTES", "5"))
QUIET_START, QUIET_END = 23, 7
CALLBACK_PREFIXES = ("pin:", "unpin:", "bot:", "custom:", "preset:", "manual:", "calc:", "proof:", "life:",
                     "refresh:", "clear:", "test:", "digest:", "menu:", "set:", "snooze:", "help:")
series_cache: Dict[str, dict] = {}
ticker_ids: Dict[str, str] = {}
job_runs: Dict[str, str] = {}
recent_errors = deque(maxlen=20)
last_discovery_at = 0.0
outage_notified = False
series_counts: Dict[str, int] = {}
HOLD_DAYS = {"scalp": 2, "short_hold": 7, "long_hold": 30}
LEARN_WINDOW = 100
MIN_LEARN_SAMPLE = 8
MIN_BLOCK_SAMPLE = 10
REPICK_DAYS = 7
recommended: Dict[str, dict] = {}
STOP_RULES = {"scalp": (0.10, 0.08, 0.25), "short_hold": (0.20, 0.12, 0.35), "long_hold": (0.30, 0.15, 0.50)}

BENIGN_ERROR_PATTERNS = (
    "query is too old",
    "query id is invalid",
    "message is not modified",
    "message to edit not found",
)

CONFLICT_PATTERNS = ("conflict", "terminated by other getupdates")

# Load time estimates (seconds) per panel type
LOAD_ETA = {
    "search": 5,
    "picks": 8,
    "top": 8,
    "watchlist": 4,
    "digest": 2,
    "proof": 3,
    "calc": 2,
    "test": 12,
    "settings": 1,
    "help": 1,
    "menu": 1,
    "prompt": 1,
    "default": 3,
}


def loading_text(label: str, kind: str = "default") -> str:
    eta = LOAD_ETA.get(kind, LOAD_ETA["default"])
    return f"{label} (~{eta}s)"


def is_benign_error(msg: str) -> bool:
    low = (msg or "").lower()
    if any(p in low for p in CONFLICT_PATTERNS):
        return False
    return any(p in low for p in BENIGN_ERROR_PATTERNS)


class ErrorMemory(logging.Handler):
    """Deduplicated error memory: same message increments a counter."""
    def emit(self, record):
        msg = f"{datetime.now(timezone.utc):%m-%d %H:%M} UTC {record.getMessage()[:140]}"
        if is_benign_error(msg):
            return
        # Compact duplicate storage: same base message (strip timestamp) -> count
        base = record.getMessage()[:140]
        existing = [e for e in recent_errors if e.split("UTC ", 1)[-1] == base]
        recent_errors.append(f"{datetime.now(timezone.utc):%m-%d %H:%M} UTC {base}")
        # Keep only last 20 entries
        while len(recent_errors) > 20:
            recent_errors.popleft()


def dedup_errors() -> List[str]:
    """Group recent_errors by their message body, return 'xN message' lines."""
    bodies = Counter(e.split("UTC ", 1)[-1] for e in recent_errors)
    lines = []
    for body, count in bodies.most_common():
        lines.append(f"×{count} {body[:110]}" if count > 1 else body[:110])
    return lines


def load_state():
    global users, learning_state, scored_alerts, discovery_offset, ticker_titles, ticker_ids, ticker_first_seen
    source = STATE_FILE if STATE_FILE.exists() else OLD_STATE_FILE
    if not source.exists():
        return
    try:
        data = json.loads(source.read_text())
        users = {}
        for cid, u in data.get("users", {}).items():
            ensure_user(cid)
            users[cid].update(u)
            users[cid]["watchlist"] = set(u.get("watchlist", []))
        learning_state.update(data.get("learning_state", {}))
        scored_alerts = data.get("scored_alerts", [])
        discovery_offset = int(data.get("discovery_offset", 0))
        ticker_titles = data.get("ticker_titles", {})
        ticker_ids = data.get("ticker_ids", {})
        ticker_first_seen = {k: float(v) for k, v in data.get("ticker_first_seen", {}).items()}
        recommended.update(data.get("recommended", {}))
        market_pool.update(data.get("market_pool", {}))
        for k, v in data.get("price_history", {}).items():
            try:
                price_history[k] = [(datetime.fromisoformat(t), p) for t, p in v]
            except (TypeError, ValueError):
                pass
        logger.info(f"State loaded ({len(users)} users, {len(market_pool)} markets)")
    except Exception as e:
        logger.error(f"Load failed: {e}")


def trim_results(results: List[dict]) -> List[dict]:
    shadows = [r for r in results if r.get("shadow")][-100:]
    real = [r for r in results if not r.get("shadow")][-200:]
    keep = {id(r) for r in shadows + real}
    return [r for r in results if id(r) in keep]


def save_state() -> bool:
    try:
        data = {
            "users": {cid: {**u, "watchlist": list(u.get("watchlist", []))} for cid, u in users.items()},
            "learning_state": {k: dict(v) if isinstance(v, dict) else v for k, v in list(learning_state.items())},
            "scored_alerts": trim_results(scored_alerts),
            "discovery_offset": discovery_offset,
            "ticker_titles": dict(ticker_titles),
            "ticker_ids": dict(ticker_ids),
            "ticker_first_seen": dict(ticker_first_seen),
            "recommended": dict(list(recommended.items())[-300:]),
            "market_pool": dict(list(market_pool.items())),
            "price_history": {k: [(t.isoformat(), p) for t, p in v[-60:]] for k, v in list(price_history.items())},
        }
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(STATE_FILE)
        return True
    except Exception as e:
        logger.error(f"Save failed: {e}")
        return False


def ensure_user(chat_id: str):
    if chat_id not in users:
        users[chat_id] = {
            "watchlist": set(),
            "alert_mode": "all",
            "mode": "busy",
            "category_filter": "everything",
            "price_filter": "any",
            "show_holds": "long_only",
            "show_scalps": "big_only",
            "custom_targets": {},
            "pin_entries": {},
            "pending_custom": None,
            "pending_calc": None,
        }


def is_allowed(chat_id: str) -> bool:
    return chat_id == OWNER_CHAT_ID or chat_id in users


def is_admin(chat_id: str) -> bool:
    return chat_id == OWNER_CHAT_ID


def clean_title(title: str, max_len: int = 90) -> str:
    if not title:
        return "Unknown"
    cleaned = re.sub(r'\s+', ' ', title).strip()
    cleaned = re.sub(r'\s*\?$', '', cleaned)
    if len(cleaned) <= max_len:
        return cleaned
    cut = cleaned[:max_len].rsplit(' ', 1)[0]
    return (cut or cleaned[:max_len]).rstrip() + "…"


def get_display_title(market: dict) -> str:
    title = (market.get("title") or "").strip()
    sub = (market.get("yes_sub_title") or market.get("subtitle") or "").strip()
    if sub and sub.lower() not in title.lower():
        full = f"{title} — {sub}" if title else sub
    else:
        full = title or sub or market.get("ticker") or "Unknown"
    return clean_title(full, 90)


def get_header_emoji():
    try:
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo("America/New_York"))
        hour = now.hour
        month, day = now.month, now.day
    except Exception:
        now = datetime.now(timezone.utc)
        hour = (now.hour - 5) % 24
        month, day = now.month, now.day
    holidays = {
        (12, 24): ["🎄", "🎁"], (12, 25): ["🎄", "🎁"], (12, 26): ["🎄", "🎁"],
        (12, 31): ["🥂", "🎊"], (1, 1): ["🥂", "🎊"],
        (2, 14): ["💗", "💝"],
        (10, 31): ["🎃", "🦇"],
    }
    if (month, day) in holidays:
        return random.choice(holidays[(month, day)])
    if hour < 12:
        return random.choice(["🥞", "☕️", "🥓", "🍩"])
    return random.choice(["🍖", "🥩", "🦞", "🍞"])


def kalshi_get(path, params=None, timeout=10):
    last_err = None
    for base in (KALSHI_BASE, KALSHI_BASE_FALLBACK):
        for attempt in range(3):
            try:
                r = requests.get(f"{base}{path}", params=params, timeout=timeout)
                if r.status_code == 200:
                    return r
                last_err = str(r.status_code)
                if r.status_code == 429:
                    time.sleep(1 + attempt * 2)
                    continue
                if 400 <= r.status_code < 500:
                    logger.warning(f"API {r.status_code} on {path}")
                    return None
            except requests.Timeout:
                last_err = "timeout"
                time.sleep(0.5 + attempt)
            except Exception as e:
                last_err = str(e)
                time.sleep(0.5 + attempt)
    logger.warning(f"Kalshi GET {path} failed: {last_err}")
    return None


def is_media_series(series):
    try:
        text = f"{series.get('title', '')} {series.get('ticker', '')}".lower()
        return any(k in text for k in MEDIA_KEYWORDS)
    except Exception:
        return False


def get_market_price(market) -> Optional[float]:
    try:
        def to_f(v):
            if v is None:
                return None
            try:
                return float(v)
            except Exception:
                return None
        bid = to_f(market.get("yes_bid_dollars") or market.get("yes_bid"))
        ask = to_f(market.get("yes_ask_dollars") or market.get("yes_ask"))
        last = to_f(market.get("last_price_dollars") or market.get("last_price"))
        if bid and ask and bid > 0 and ask > 0:
            mid = (bid + ask) / 2
            return mid if mid <= 1 else mid / 100
        if last and last > 0:
            return last if last <= 1 else last / 100
        return None
    except Exception:
        return None


def refresh_market(ticker: str) -> Optional[dict]:
    if not ticker:
        return None
    r = kalshi_get(f"/markets/{ticker}", timeout=7)
    if not r:
        return None
    try:
        m = r.json().get("market") or {}
        if not m:
            return None
        existing = market_pool.get(ticker, {})
        merged = {**existing, **m}
        if "_series" not in merged:
            merged["_series"] = m.get("series_ticker") or existing.get("_series") or ""
        market_pool[ticker] = merged
        ticker_titles[ticker] = get_display_title(merged)
        if ticker not in ticker_first_seen:
            ticker_first_seen[ticker] = time.time()
        return merged
    except Exception:
        return None


def is_new_market(ticker: str) -> bool:
    ts = ticker_first_seen.get(ticker)
    return bool(ts) and (time.time() - ts) < NEW_MARKET_WINDOW


def new_marker(ticker: str) -> str:
    return " 🆕" if is_new_market(ticker) else ""


def build_kalshi_url(market: dict) -> str:
    try:
        title = (market.get("title") or market.get("yes_sub_title") or "").strip()
        ticker = (market.get("ticker") or "").strip()
        query = title or ticker
        if query:
            clean = re.sub(r'[^a-zA-Z0-9\s]', ' ', query)
            clean = re.sub(r'\s+', ' ', clean).strip()[:80]
            if clean:
                return f"https://kalshi.com/search?q={requests.utils.quote(clean)}"
    except Exception as e:
        logger.warning(f"URL build failed: {e}")
    return "https://kalshi.com/category/entertainment"


def detect_category(title: str, ticker: str) -> str:
    text = f"{title} {ticker}".lower()
    if any(x in text for x in ["actor", "actress", "cast", "role", "perform"]):
        return "actors"
    if any(x in text for x in ["oscar", "award", "nomination"]):
        return "awards"
    if any(x in text for x in ["movie", "film", "box office"]):
        return "movies"
    return "other"


def get_strength(score: int, signals: int) -> str:
    th = learning_state.get("strong_threshold", 55)
    if score >= th and signals >= 2:
        return "Strong"
    if score >= 25 or signals >= 1:
        return "Standard"
    return "Weak"


def get_pick_type(price: float, move_1h: Optional[float], is_strong: bool, spread: float = 1.0, vol_ratio: float = 1.0) -> Tuple[str, str]:
    move = abs(move_1h or 0)
    if move >= 6 and spread <= 0.03 and vol_ratio >= 1.5:
        return "scalp", "🔪"
    if move >= 8 and vol_ratio >= 1.2:
        return "scalp", "🔪"
    if move >= 3 and spread <= 0.04:
        return "scalp", "🥄"
    if is_strong and price <= 0.22 and move < 4:
        return "long_hold", "🔐"
    if price <= 0.22 and move < 3:
        return "long_hold", "🔐"
    return "short_hold", "🔐"


def format_action(pick_type: str, price: float, emoji: str) -> str:
    pct = int(price * 100)
    if pick_type == "scalp":
        if emoji == "🔪":
            return f"🔪 Scalp YES — enter under {pct+2}%, exit {pct+8}–{pct+12}%"
        return f"🥄 Scalp YES — enter under {pct+2}%, exit {pct+3}–{pct+6}%"
    if pick_type == "long_hold":
        return f"🔐 Long hold YES — enter under {pct+3}%, target {min(90, pct+30)}%"
    return f"🔐 Short hold YES — enter under {pct+3}%, target {min(90, pct+15)}–{min(95, pct+25)}%"


def get_target_and_stop(pick: dict, custom: Optional[dict] = None) -> Tuple[float, float]:
    price = pick.get("price") or 0.3
    if custom and custom.get("profit") is not None:
        target = max(0.01, min(0.99, custom["profit"] / 100.0))
        stop_pct = custom.get("stop")
        if stop_pct is not None:
            stop = max(0.01, min(0.99, stop_pct / 100.0))
        else:
            stop = max(0.01, price - 0.12)
        return target, stop
    pick_type = pick.get("pick_type", "short_hold")
    gain, max_points, max_share = STOP_RULES.get(pick_type, STOP_RULES["short_hold"])
    target = min(0.95, price + gain)
    stop = max(0.01, price - min(max_points, price * max_share))
    return target, stop


def kalshi_taker_fee(contracts: float, price: float) -> float:
    if contracts <= 0 or price <= 0 or price >= 1:
        return 0.0
    raw = 0.07 * contracts * price * (1 - price)
    return math.ceil(raw * 100) / 100


def contracts_for_total(amount: float, price: float) -> float:
    factor = price * (1 + 0.07 * (1 - price))
    return amount / factor


def passes_filters(pick: dict, udata: dict) -> bool:
    mode = udata.get("mode", "busy")
    if mode == "calm" and pick.get("strength") != "Strong":
        return False
    cat = udata.get("category_filter", "everything")
    if cat != "everything" and pick.get("category") != cat:
        return False
    pf = udata.get("price_filter", "any")
    price = pick.get("price") or 0
    if pf == "under40" and price > 0.40:
        return False
    if pf == "30" and price > 0.30:
        return False
    if pf == "20" and price > 0.20:
        return False
    return True


def alert_eligible(pick: dict, udata: dict) -> bool:
    if not passes_filters(pick, udata):
        return False
    mode = udata.get("alert_mode", "all")
    if mode == "watchlist" and pick["ticker"] not in udata.get("watchlist", set()):
        return False
    show_holds = udata.get("show_holds", "long_only")
    show_scalps = udata.get("show_scalps", "big_only")
    ptype = pick.get("pick_type")
    emoji = pick.get("emoji")
    if ptype == "scalp":
        if show_scalps == "none":
            return False
        if show_scalps == "all":
            return True
        if show_scalps == "big_only":
            return emoji == "🔪"
        if show_scalps == "small_only":
            return emoji == "🥄"
        return False
    if ptype in ("long_hold", "short_hold"):
        if show_holds == "none":
            return False
        if show_holds == "all":
            return True
        if show_holds == "long_only":
            return ptype == "long_hold"
        return False
    return False


KNOWN_SERIES = [
    "KXROLEINPRODUCTIONDOOMSDAY", "KXROLEINPRODUCTION", "KXMOVIECAST",
    "KXPERFORMROLE", "KXSAGAWARDCAST", "KXOSCARCASTING",
]


def get_entertainment_markets(target=MAX_POOL):
    global last_discovery_error, empty_scan_count
    markets = []
    try:
        for st in KNOWN_SERIES:
            mr = kalshi_get("/markets", params={"series_ticker": st, "status": "open", "limit": 100})
            if mr is None:
                # retry once after brief pause to avoid -1 on transient rate-limit
                time.sleep(1.0)
                mr = kalshi_get("/markets", params={"series_ticker": st, "status": "open", "limit": 100})
            found = [m for m in (mr.json().get("markets", []) if mr else []) if is_open(m)]
            series_counts[st] = len(found) if mr else -1
            for m in found:
                m["_series"] = st
            markets.extend(found)
            time.sleep(0.25)  # spacing to prevent Kalshi throttle
        if not markets:
            r = kalshi_get("/series", params={"category": "Entertainment"}, timeout=20)
            others = [x.get("ticker") for x in (r.json().get("series", []) if r else [])
                      if is_media_series(x) and x.get("ticker") not in KNOWN_SERIES]
            for st in others[:25]:
                mr = kalshi_get("/markets", params={"series_ticker": st, "status": "open", "limit": 100})
                found = [m for m in (mr.json().get("markets", []) if mr else []) if is_open(m)]
                if found:
                    series_counts[st] = len(found)
                for m in found:
                    m["_series"] = st
                markets.extend(found)
        if markets:
            last_discovery_error = ""
        else:
            last_discovery_error = "No active entertainment markets found"
            empty_scan_count += 1
    except Exception as e:
        last_discovery_error = str(e)
        logger.error(f"Discovery error: {e}")
    return markets[:target]


def update_pool(markets):
    now = time.time()
    for m in markets or []:
        t = m.get("ticker")
        if t:
            m.setdefault("_series", m.get("series_ticker") or "")
            market_pool[t] = m
            ticker_titles[t] = get_display_title(m)
            if t not in ticker_first_seen:
                ticker_first_seen[t] = now
    for k, m in list(market_pool.items()):
        if m.get("status") and not is_open(m):
            market_pool.pop(k, None)
    for k in list(market_pool.keys())[:-MAX_POOL]:
        market_pool.pop(k, None)


def search_markets(query: str, limit=8):
    results = []
    words = [w.lower() for w in query.split() if len(w) > 1]
    if not words:
        return results
    try:
        resp = kalshi_get("/series", params={"category": "Entertainment"}, timeout=20)
        if not resp:
            resp = kalshi_get("/series", timeout=20)
        if not resp:
            return results
        series_list = resp.json().get("series", [])
        matching_series = []
        other_series = []
        for s in series_list:
            text = f"{s.get('title','')} {s.get('ticker','')}".lower()
            if any(w in text for w in words) or is_media_series(s):
                if any(w in text for w in words):
                    matching_series.append(s)
                elif is_media_series(s):
                    other_series.append(s)
        to_check = matching_series[:40] + other_series[:20]
        for s in to_check:
            if len(results) >= limit:
                break
            st = s.get("ticker")
            if not st:
                continue
            mr = kalshi_get("/markets", params={"series_ticker": st, "status": "open", "limit": 10}, timeout=6)
            if mr:
                for m in mr.json().get("markets", []):
                    text = f"{m.get('title','')} {m.get('ticker','')} {m.get('yes_sub_title','')}".lower()
                    if any(w in text for w in words):
                        m["_closed"] = False
                        m["_series"] = st
                        results.append(m)
                        if len(results) >= limit:
                            break
            if len(results) >= limit:
                break
        return results
    except Exception as e:
        logger.warning(f"Search error: {e}")
        return results


def get_close_info(market: dict) -> Tuple[Optional[str], Optional[int]]:
    raw = (
        market.get("close_time")
        or market.get("expected_expiration_time")
        or market.get("latest_expiration_time")
        or market.get("expiration_time")
        or ""
    )
    if not raw:
        return None, None
    try:
        raw = str(raw).replace("Z", "+00:00")
        if "." in raw and "+" in raw:
            raw = raw.split(".")[0] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        days = max(0, (dt - now).days)
        label = dt.strftime("%b %d, %Y")
        return label, days
    except Exception as e:
        logger.warning(f"close parse failed: {raw} {e}")
        return None, None


def get_extra_signals(ticker: str) -> dict:
    out = {"oi": None, "imbalance": None, "yes_trades": None, "depth": None}
    try:
        ob = kalshi_get(f"/markets/{ticker}/orderbook", params={"depth": 5}, timeout=6)
        if ob:
            book = ob.json().get("orderbook_fp") or {}
            yes_sz = sum(to_float(x[1]) for x in (book.get("yes_dollars") or [])[-3:])
            no_sz = sum(to_float(x[1]) for x in (book.get("no_dollars") or [])[-3:])
            out["depth"] = (yes_sz, no_sz)
            if yes_sz + no_sz > 0:
                out["imbalance"] = (yes_sz - no_sz) / (yes_sz + no_sz)
        tr = kalshi_get("/markets/trades", params={"ticker": ticker, "limit": 20}, timeout=6)
        if tr:
            trades = tr.json().get("trades") or []
            if trades:
                yes_ct = sum(1 for t in trades if (t.get("taker_outcome_side") or t.get("taker_side")) == "yes")
                out["yes_trades"] = yes_ct / len(trades)
    except Exception as e:
        logger.warning(f"Signals failed for {ticker}: {e}")
    return out


def make_pick(ticker, title, price, moves, volume, is_new, spread=0.05, vol_ratio=1.0, days_left=None, extra=None) -> dict:
    score = 0
    signals = 0
    reasons = []
    move_1h = moves.get("1h")
    move = abs(move_1h or 0)

    if price <= 0.22:
        score += 28
        signals += 1
        reasons.append("Low price")
    elif price <= 0.32:
        score += 16
        signals += 1
        reasons.append("Good price")
    elif price <= 0.40:
        score += 6
        reasons.append("Fair price")

    if move >= 8:
        score += 22
        signals += 1
        reasons.append(f"{move:.0f}pt move")
    elif move >= 5:
        score += 14
        signals += 1
        reasons.append(f"{move:.0f}pt move")
    elif move >= 3:
        score += 6
        signals += 1

    if spread <= 0.02:
        score += 14
        signals += 1
        reasons.append("Tight spread")
    elif spread <= 0.03:
        score += 7
        signals += 1
        reasons.append("Tight spread")
    elif spread <= 0.05:
        score += 2

    if vol_ratio >= 2.0:
        score += 16
        signals += 1
        reasons.append(f"Vol {vol_ratio:.1f}x")
    elif vol_ratio >= 1.5:
        score += 8
        reasons.append(f"Vol {vol_ratio:.1f}x")
    elif volume > 50:
        score += 3
        reasons.append("Volume up")

    if is_new:
        score += 8
        signals += 1
        reasons.append("New")

    if days_left is not None:
        if days_left <= 3:
            score += 6
            reasons.append(f"Closes in {days_left}d")
        elif days_left <= 7:
            score += 3
            reasons.append(f"Closes in {days_left}d")
        elif days_left >= 60:
            score -= 2
            reasons.append("Long runway")

    if price <= 0.25 and vol_ratio >= 1.5:
        score += 6
        reasons.append("Price + volume")

    if move >= 5 and spread <= 0.04:
        score += 4
        reasons.append("Active range")

    if move < 3 and vol_ratio >= 1.5 and price <= 0.30:
        score += 5
        reasons.append("Quiet volume")

    if days_left is not None and days_left <= 7 and price <= 0.25:
        score += 4
        reasons.append("Time + price")

    if move_1h is not None and move_1h > 2 and vol_ratio >= 1.3:
        score += 5
        reasons.append("Lag up")

    if extra and extra.get("oi") and extra["oi"] > 100:
        score += 4
        reasons.append("High OI")

    if extra and extra.get("imbalance") is not None and extra["imbalance"] > 0.2:
        score += 5
        reasons.append("Bid skew")

    if extra and extra.get("yes_trades") is not None and extra["yes_trades"] > 0.6:
        score += 4
        reasons.append("Yes flow")

    strength = get_strength(score, signals)
    is_strong = strength == "Strong"
    pick_type, emoji = get_pick_type(price, move_1h, is_strong, spread, vol_ratio)
    weight = learning_state["type_weights"].get(pick_type, 1.0)
    score = int(score * weight)

    return {
        "ticker": ticker,
        "title": title,
        "price": price,
        "score": score,
        "strength": strength,
        "pick_type": pick_type,
        "emoji": emoji,
        "reasons": reasons[:3] or ["Limited data"],
        "action": format_action(pick_type, price, emoji),
        "category": detect_category(title, ticker),
    }


def menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🍃 Fresh Picks", callback_data="menu:picks"),
         InlineKeyboardButton("🍿 Watchlist", callback_data="menu:watch")],
        [InlineKeyboardButton("🔍 Search", callback_data="menu:search"),
         InlineKeyboardButton("⚙️ Settings", callback_data="menu:settings")],
        [InlineKeyboardButton("📊 Digest", callback_data="digest:day"),
         InlineKeyboardButton("❓ Help", callback_data="menu:help")],
    ])


def settings_keyboard(udata: dict) -> InlineKeyboardMarkup:
    def row(current, value, label, data):
        return [InlineKeyboardButton(f"{'🟩' if current == value else '🟥'} {label}", callback_data=data)]

    busy = udata.get("mode", "busy") == "busy"
    mode, holds = udata.get("alert_mode", "all"), udata.get("show_holds", "long_only")
    scalps, cat = udata.get("show_scalps", "big_only"), udata.get("category_filter", "everything")
    price = udata.get("price_filter", "any")
    snooze = "🟥 Snooze alerts"
    if is_snoozed(udata):
        left = datetime.fromisoformat(udata["snooze_until"]) - datetime.now(timezone.utc)
        snooze = f"🟦 Snoozed, {math.ceil(left.total_seconds() / 3600)}h left"
    rows = [[InlineKeyboardButton(f"{'🟢' if busy else '⚪'} Busy", callback_data="set:mode:busy"),
             InlineKeyboardButton(f"{'⚪' if busy else '🟢'} Calm", callback_data="set:mode:calm")]]
    for current, kind, options in (
        (mode, "alerts", [("all", "All alerts"), ("watchlist", "Watchlist only")]),
        (holds, "holds", [("long_only", "Long holds"), ("all", "All holds"), ("none", "No holds")]),
        (scalps, "scalps", [("big_only", "Big scalps"), ("small_only", "Small scalps"), ("all", "All scalps"), ("none", "No scalps")]),
        (cat, "cat", [("everything", "All categories"), ("actors", "Actors only"), ("awards", "Awards only"), ("movies", "Movies only")]),
        (price, "price", [("any", "Any price"), ("under40", "Under 40%"), ("30", "Under 30%"), ("20", "Under 20%")]),
    ):
        rows += [row(current, value, label, f"set:{kind}:{value}") for value, label in options]
    rows += [[InlineKeyboardButton(snooze, callback_data="set:snooze")]]
    rows += [[InlineKeyboardButton("❓ Help", callback_data="menu:help")]]
    return InlineKeyboardMarkup(rows)


def build_alert_text(pick: dict, close_label: Optional[str], days_left: Optional[int]) -> str:
    close_line = f"Closes: {close_label} ({days_left}d)\n" if close_label and days_left is not None else ""
    note = "📈 Better move\n" if pick.get("note") == "better move" else ""
    new = new_marker(pick["ticker"])
    return (
        f"{pick['emoji']} {pick['pick_type'].replace('_', ' ').title()}{new}\n\n"
        f"{note}"
        f"{pick['title']}\n\n"
        f"Current: {pick['price']:.0%}\n"
        f"{close_line}"
        f"→ {pick['action']}\n"
        f"Strength: {pick['strength']}\n"
        f"Why: {' • '.join(pick['reasons'])}"
    )


def build_alert_keyboard(ticker: str, market: dict) -> InlineKeyboardMarkup:
    t = cb(ticker)
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("📌", callback_data=f"pin:{t}"),
        InlineKeyboardButton("🧮", callback_data=f"calc:{t}"),
        InlineKeyboardButton("📋", callback_data=f"proof:{t}"),
        InlineKeyboardButton("🔁", callback_data=f"refresh:alert:{t}"),
        InlineKeyboardButton("🔗", url=build_kalshi_url(market)),
    ]])


async def check_markets_and_alert(context: ContextTypes.DEFAULT_TYPE = None):
    global alerts_today, last_alert_day, outage_notified
    job_runs["alerts"] = f"{eastern_now():%m-%d %I:%M %p}"
    try:
        await refresh_pool(force=True)
        if time.time() - last_discovery_at > 600 and await asyncio.to_thread(check_kalshi_status) == "down":
            if not outage_notified and not in_quiet_hours() and context and context.bot:
                for cid, udata in list(users.items()):
                    if not is_snoozed(udata):
                        try:
                            await context.bot.send_message(cid, "⚠️ Kalshi appears down. Picks may be delayed. Checking again soon.")
                            outage_notified = True
                        except Exception as e:
                            logger.warning(f"Outage notice failed: {e}")
            return
        outage_notified = False
        for ticker, m in list(market_pool.items()):
            price = get_market_price(m)
            if price is not None:
                record_price(ticker, price)
        await asyncio.to_thread(update_scored)
        ranked, _ = await asyncio.to_thread(ranked_picks)
        ranked = [p for p in ranked if p["strength"] != "Weak" and p["score"] >= 30]
        for p in ranked[:10]:
            record_pick(p)
        if in_quiet_hours() or not (context and context.bot):
            save_state()
            return
        today = eastern_now().date()
        if last_alert_day != today:
            alerts_today, last_alert_day = 0, today
        now = datetime.now(timezone.utc)
        for cid, udata in list(users.items()):
            if is_snoozed(udata):
                continue
            recent = [t for t in user_alert_counts.get(cid, []) if now - t < timedelta(hours=1)]
            if len(recent) >= 6:
                continue
            sent = udata.setdefault("alerted", {})
            fresh = []
            for p in ranked:
                if not alert_eligible(p, udata):
                    continue
                prev = sent.get(p["ticker"])
                if prev:
                    age = now - datetime.fromisoformat(prev[0])
                    moved = abs(p["price"] - prev[1]) >= 0.03 - 1e-9
                    if age < timedelta(minutes=40) or (age < timedelta(hours=24) and not moved):
                        continue
                fresh.append(p)
                if len(fresh) == 3:
                    break
            if not fresh:
                continue
            blocks = [await asyncio.to_thread(pick_block, p, i) for i, p in enumerate(fresh, 1)]
            if fresh[0]["pick_type"] == "scalp":
                header = f"{fresh[0]['emoji']} SCALP ALERT {fresh[0]['emoji']}"
            else:
                icon = get_header_emoji()
                header = f"{icon} BUY ALERT {icon}"
            text = header + "\n\n" + "\n".join(blocks)
            try:
                await context.bot.send_message(cid, text[:4096], reply_markup=InlineKeyboardMarkup(
                    [pick_row(p, i) for i, p in enumerate(fresh, 1)]))
            except Exception as e:
                if "blocked" in str(e).lower() or "forbidden" in str(e).lower():
                    users.pop(cid, None)
                else:
                    logger.error(f"Alert send failed: {e}")
                continue
            user_alert_counts[cid] = recent + [now]
            alerts_today += len(fresh)
            for p in fresh:
                sent[p["ticker"]] = [now.isoformat(), p["price"]]
                record_pick(p)
        save_state()
        if sum(1 for r in scored_alerts if not r.get("shadow")) >= UPGRADE_GOAL and not learning_state.get("upgrade_notified"):
            learning_state["upgrade_notified"] = True
            save_state()
            await context.bot.send_message(OWNER_CHAT_ID, "🎉 Goal reached. Send /test to review.")
    except Exception as e:
        logger.error(f"Check failed: {e}", exc_info=True)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        await update.message.reply_text("No access yet.")
        return
    ensure_user(cid)
    await panel(context, cid, "start", welcome_text(), menu_keyboard())


async def menu_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if is_allowed(cid):
        await panel(context, cid, "menu", loading_text("Menu", "menu"), menu_keyboard())


async def picks_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    await send_picks(update.effective_chat.id, context)


async def send_picks(chat_id, context, edit_message=None):
    cid = str(chat_id)
    ensure_user(cid)
    if edit_message is None:
        await panel(context, cid, "picks", loading_text("🍃 Loading picks…", "picks"))
    else:
        await panel(context, cid, "picks", loading_text("🔄 Finding new picks…", "picks"), message=edit_message)
    await refresh_pool(force=True)
    ranked, rejected = await asyncio.to_thread(ranked_picks)
    chosen = [p for p in ranked if passes_filters(p, users[cid])][:3]
    blocks = [await asyncio.to_thread(pick_block, p, i) for i, p in enumerate(chosen, 1)]
    lines = ["🍃 Fresh Picks\n"] + blocks
    if not market_pool:
        lines.append(f"Can’t load Kalshi right now.\n{last_discovery_error}")
    elif not chosen:
        why = ", ".join(f"{n} {r}" for r, n in sorted(rejected.items(), key=lambda x: -x[1])[:4])
        lines.append("Nothing passes the quality bar and your filters right now."
                     + (f"\nSkipped: {why}" if why else ""))
    lines.append(f"Updated {eastern_now():%I:%M %p} ET · Rule-based, not financial advice")
    buttons = [pick_row(p, i) for i, p in enumerate(chosen, 1)]
    buttons.append([InlineKeyboardButton("🔄 New Picks", callback_data="refresh:picks")])
    await panel(context, cid, "picks", "\n".join(lines)[:4096], InlineKeyboardMarkup(buttons), edit_message)


async def watchlist_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    await send_watchlist(cid, context)


async def send_watchlist(chat_id: str, context, message=None):
    ensure_user(chat_id)
    if message is None:
        await panel(context, chat_id, "watch", loading_text("🍿 Loading watchlist…", "watchlist"))
    else:
        await panel(context, chat_id, "watch", loading_text("🔁 Refreshing watchlist…", "watchlist"), message=message)
    for ticker in list(users[chat_id].get("watchlist", set())):
        await asyncio.to_thread(refresh_market, ticker)
    text, kb = watch_view(chat_id)
    await panel(context, chat_id, "watch", text, kb, message)


async def settings_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if is_allowed(cid):
        ensure_user(cid)
        await panel(context, cid, "settings", loading_text("🔔 Alert settings", "settings"), settings_keyboard(users[cid]))


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if is_allowed(cid):
        await show_help(cid, context)


async def list_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if is_allowed(cid):
        await panel(context, cid, "list", "/start /menu /picks /watchlist /top /settings /help /list /digest"
                    + (" /test" if is_admin(cid) else ""))


async def digest_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    ensure_user(cid)
    await panel(context, cid, "digest_choose", loading_text("📊 Pick a digest", "digest"),
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("📊 Today", callback_data="digest:day")],
                    [InlineKeyboardButton("🏆 Weekly", callback_data="digest:week")],
                ]))


async def test_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_admin(cid):
        return
    try:
        await panel(context, cid, "test", loading_text("🧪 Running checks…", "test"))
        heal_notes = await asyncio.to_thread(self_heal)
        await refresh_pool(force=True)
        names = [j.name for j in context.job_queue.jobs()]
        checks = await asyncio.to_thread(run_self_check, names)
        failed = sum(1 for ok, _ in checks if not ok)
        header = f"🧪 TEST · {eastern_now():%I:%M %p} ET\n{failed} issue(s)\n\n"
        if heal_notes:
            header += "🛠️ Auto-fixed / notices:\n" + "\n".join(f"• {n}" for n in heal_notes) + "\n\n"
        text = (header + "\n".join(goal_stats()) + "\n\n"
                + "\n".join(f"{'🟢' if ok else '🔴'} {label}" for ok, label in checks))
        if recent_errors:
            dedup = dedup_errors()
            text += "\n\nUnique errors:\n" + "\n".join(dedup[:3])
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔑 Show key", callback_data="test:key")]])
        await panel(context, cid, "here", text[:4096], kb, SimpleRef(context, cid, users[cid]["panels"]["test"]))
    except Exception as e:
        logger.error(f"test_cmd failed: {e}", exc_info=True)
        await update.message.reply_text(f"Test failed: {str(e)[:200]}")


async def top_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    ensure_user(cid)
    await panel(context, cid, "top", loading_text("⭐ Loading top pick…", "top"))
    await refresh_pool()
    ranked, _ = await asyncio.to_thread(ranked_picks)
    ranked = [p for p in ranked if passes_filters(p, users[cid])]
    digest = [InlineKeyboardButton("📊 Today", callback_data="digest:day"),
              InlineKeyboardButton("🏆 Weekly", callback_data="digest:week")]
    if ranked:
        text = "⭐ TOP PICK ⭐\n\n" + await asyncio.to_thread(pick_block, ranked[0], 1)
        kb = InlineKeyboardMarkup([pick_row(ranked[0], 1), digest])
    else:
        text, kb = "⭐ TOP PICK ⭐\n\nNothing passes the quality bar right now.", InlineKeyboardMarkup([digest])
    await panel(context, cid, "top", text, kb)


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data or ""
    cid = str(query.message.chat_id)
    answered = False

    async def toast(text=None, alert=False):
        nonlocal answered
        if not answered:
            answered = True
            try:
                await query.answer(text, show_alert=alert)
            except Exception as e:
                if not is_benign_error(str(e)):
                    logger.warning(f"toast failed: {e}")

    if not is_allowed(cid):
        await toast("No access yet.", True)
        return
    ensure_user(cid)
    u = users[cid]
    msg = query.message
    try:
        action, _, arg = data.partition(":")
        if action == "pin":
            ticker = uncb(arg)
            if ticker in u["watchlist"]:
                await toast("Already pinned")
            else:
                m = await asyncio.to_thread(refresh_market, ticker) or market_pool.get(ticker, {})
                price = get_market_price(m)
                u["watchlist"].add(ticker)
                if price is not None:
                    u["pin_entries"][ticker] = price
                    u.setdefault("watch_last", {})[ticker] = price
                    thesis = recommended.get(ticker)
                    fresh = thesis and datetime.now(timezone.utc) - datetime.fromisoformat(thesis["at"]) < timedelta(hours=24)
                    if not fresh:
                        pick = score_market(m)
                        thesis = thesis_of(pick) if pick else {}
                    u.setdefault("theses", {})[ticker] = {**thesis, "at": datetime.now(timezone.utc).isoformat()}
                    u.setdefault("pin_targets", {})[ticker] = list(get_target_and_stop(
                        {"price": price, "pick_type": thesis.get("type", "short_hold")}))
                    u.setdefault("sell_state", {}).pop(ticker, None)
                await toast("📌 Pinned. I’ll alert you on price moves.")
        elif action in ("unpin", "bot"):
            ticker = uncb(arg)
            u["custom_targets"].pop(ticker, None)
            if action == "unpin":
                u["watchlist"].discard(ticker)
                for key in ("pin_entries", "watch_last", "pin_targets", "theses", "sell_state"):
                    u.get(key, {}).pop(ticker, None)
                if ticker in u.get("watch_done", []):
                    u["watch_done"].remove(ticker)
            await toast("Removed" if action == "unpin" else "Back to bot targets")
            text, kb = watch_view(cid)
            await panel(context, cid, "watch", text, kb, msg)
        elif action == "custom":
            rows = [[InlineKeyboardButton(f"+{n} / -{n}", callback_data=f"preset:{arg}:{n}")] for n in (10, 15, 20)]
            rows += [[InlineKeyboardButton("Manual", callback_data=f"manual:{arg}")],
                     [InlineKeyboardButton("⬅️ Back", callback_data="refresh:watch")]]
            await toast("Choose targets")
            await msg.edit_reply_markup(reply_markup=InlineKeyboardMarkup(rows))
        elif action == "preset":
            key, delta = arg.split(":")[0], int(arg.split(":")[1])
            ticker = uncb(key)
            price = get_market_price(market_pool.get(ticker, {}))
            if price is None:
                await toast("No price right now", True)
                return
            profit = max(1, min(99, round(price * 100) + delta))
            stop = max(1, min(99, round(price * 100) - delta))
            u["custom_targets"][ticker] = {"profit": profit, "stop": stop}
            u["pending_custom"] = None
            await toast(f"Set: target {profit}% · stop {stop}%")
            text, kb = watch_view(cid)
            await panel(context, cid, "watch", text, kb, msg)
        elif action in ("manual", "calc"):
            ticker = uncb(arg)
            u["pending_custom"] = ticker if action == "manual" else None
            u["pending_calc"] = ticker if action == "calc" else None
            await toast()
            prompt = ("Send exact numbers.\nExample: profit 45 stop 20" if action == "manual"
                      else f"How much for {clean_title(ticker_titles.get(ticker, ticker), 40)}?\nSend a number (example: 100)")
            await panel(context, cid, "prompt", loading_text(prompt, "prompt"))
        elif action == "proof":
            ticker = uncb(arg)
            await panel(context, cid, "proof", loading_text("📋 Checking rules…", "proof"))
            m = await asyncio.to_thread(refresh_market, ticker) or market_pool.get(ticker)
            if not m:
                await panel(context, cid, "proof", "Couldn’t load that market. Try again.")
                return
            series = await asyncio.to_thread(get_series_info, market_series(m))
            extra = await asyncio.to_thread(get_extra_signals, ticker)
            await panel(context, cid, "proof", proof_text(m, series, extra))
        elif action == "life":
            ticker = uncb(arg)
            m = market_pool.get(ticker) or await asyncio.to_thread(refresh_market, ticker) or {}
            label, days = get_close_info(m)
            info = f"Closes: {label} ({days}d)" if label else "Close time unknown"
            await toast(f"⌚ {get_display_title(m)[:120]}\n{info}", True)
        elif data == "clear:ask":
            await toast()
            await msg.edit_reply_markup(reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("Yes, clear all pins", callback_data="clear:yes")],
                [InlineKeyboardButton("No", callback_data="refresh:watch")]]))
        elif data == "clear:yes":
            u["watchlist"] = set()
            for key in ("custom_targets", "pin_entries", "watch_last", "pin_targets", "theses", "sell_state"):
                u[key] = {}
            u["watch_done"] = []
            await toast("Cleared")
            text, kb = watch_view(cid)
            await panel(context, cid, "watch", text, kb, msg)
        elif data == "test:key":
            await toast()
            await panel(context, cid, "testkey",
                        "🔑 Key\n\n🟢 passed\n🔴 needs attention\nSeries count -1 = that request failed\n"
                        "Quality pass = markets good enough to recommend\nJobs = last time each scheduled task ran\n"
                        "🛠️ = issues the bot resolved itself or notices\n"
                        "×N = same error happened N times")
        elif action == "digest":
            key, builder = ("day", day_digest) if arg == "day" else ("week", week_digest)
            await panel(context, cid, key, loading_text("📊 Loading digest…", "digest"))
            sent = await send_digest(context, key, builder, chat_id=cid)
            await toast("Updated" if sent else "Nothing to report yet", not sent)
        elif action == "menu":
            await toast()
            if arg == "picks":
                await send_picks(cid, context)
            elif arg == "watch":
                await send_watchlist(cid, context)
            elif arg == "help":
                await show_help(cid, context)
            elif arg == "settings":
                await panel(context, cid, "settings", loading_text("🔔 Alert settings", "settings"), settings_keyboard(u))
            elif arg == "search":
                await panel(context, cid, "prompt", loading_text("Send what you’re looking for.\nExample: harry potter", "prompt"))
        elif data == "refresh:picks":
            await toast("Finding new picks…")
            await send_picks(cid, context, edit_message=msg)
        elif data == "refresh:watch":
            await toast("Refreshing…")
            await panel(context, cid, "watch", loading_text("🔁 Refreshing watchlist…", "watchlist"), message=msg)
            for ticker in list(u.get("watchlist", set())):
                await asyncio.to_thread(refresh_market, ticker)
            text, kb = watch_view(cid)
            await panel(context, cid, "watch", text, kb, msg)
        elif data.startswith("refresh:alert:"):
            ticker = uncb(data.split(":", 2)[2])
            m = await asyncio.to_thread(refresh_market, ticker) or market_pool.get(ticker)
            pick = score_market(m) if m else None
            if not pick:
                await toast("No price right now", True)
                return
            await toast("Refreshed")
            text = build_alert_text(pick, pick["close_label"], pick["days_left"])
            try:
                await msg.edit_text(text, reply_markup=build_alert_keyboard(ticker, m))
            except Exception as e:
                if "not modified" not in str(e).lower():
                    raise
        elif data == "set:snooze":
            await toast()
            await msg.edit_reply_markup(reply_markup=snooze_keyboard())
        elif action == "snooze":
            if arg == "0":
                u.pop("snooze_until", None)
                await toast("Snooze cleared")
            elif arg != "back":
                u["snooze_until"] = (datetime.now(timezone.utc) + timedelta(hours=int(arg))).isoformat()
                await toast(f"Snoozed {arg}h")
            await toast()
            await msg.edit_reply_markup(reply_markup=settings_keyboard(u))
        elif action == "set":
            kind, _, val = arg.partition(":")
            field = {"mode": "mode", "alerts": "alert_mode", "cat": "category_filter",
                     "price": "price_filter", "holds": "show_holds", "scalps": "show_scalps"}.get(kind)
            if field:
                changed = u.get(field) != val
                u[field] = val
                if kind == "alerts" and val == "all":
                    u["category_filter"] = "everything"
                    u["price_filter"] = "any"
                    u["show_holds"] = "all"
                    u["show_scalps"] = "all"
                    u["mode"] = "busy"
                    await toast("All filters reset to ALL")
                else:
                    await toast("Updated" if changed else "Already on")
                await msg.edit_reply_markup(reply_markup=settings_keyboard(u))
        elif action == "help":
            await show_help(cid, context)
        await toast()
    except Exception as e:
        if not is_benign_error(str(e)):
            logger.error(f"Button {data} failed: {e}", exc_info=True)
            await toast("That didn’t work. Try again.", True)
    finally:
        save_state()


async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    ensure_user(cid)
    u = users[cid]
    text = update.message.text.strip()

    pending = u.get("pending_custom")
    if pending:
        nums = [int(n) for n in re.findall(r"\d+", text)]
        if nums:
            profit, stop = nums[0], nums[1] if len(nums) > 1 else None
            if not 1 <= profit <= 99 or (stop is not None and not 1 <= stop < profit):
                await panel(context, cid, "reply", "Use 1–99, with stop below target. Example: profit 45 stop 20")
                return
            u["custom_targets"][pending] = {"profit": profit, "stop": stop}
            u["pending_custom"] = None
            save_state()
            await panel(context, cid, "reply", f"Set: target {profit}%" + (f" · stop {stop}%" if stop else ""))
            return
        u["pending_custom"] = None

    ticker = u.get("pending_calc")
    if ticker:
        cleaned = text.replace("$", "").replace(",", "").strip()
        if re.fullmatch(r"\d+(\.\d{1,2})?", cleaned):
            amount = float(cleaned)
            if not 1 <= amount <= 100000:
                await panel(context, cid, "reply", "Amount must be between $1 and $100,000.")
                return
            u["pending_calc"] = None
            save_state()
            await panel(context, cid, "calc", loading_text("🧮 Calculating…", "calc"))
            m = await asyncio.to_thread(refresh_market, ticker) or market_pool.get(ticker, {})
            price = get_market_price(m)
            if price is None or not 0 < price < 1:
                await panel(context, cid, "reply", "No price data for that pick right now.")
                return
            entry = quote(m, "ask") or price
            target, stop = get_target_and_stop(score_market(m), u.get("custom_targets", {}).get(ticker))
            n = contracts_for_total(amount, entry)
            sign = lambda x: f"+${x:.0f}" if x >= 0 else f"-${abs(x):.0f}"
            risk = "Higher risk" if entry <= 0.25 else "Moderate risk" if entry <= 0.40 else "Lower upside"
            await panel(context, cid, "calc", (
                f"🧮 ${amount:.0f} on {clean_title(ticker_titles.get(ticker, ticker), 40)}\n\n"
                f"Entry (ask): {entry:.0%} · ~{n:.0f} contracts\nFee: ${kalshi_taker_fee(n, entry):.2f}\n\n"
                f"Hold to resolution\nYES: {sign(n - amount)}\nNO: {sign(-amount)}\n\n"
                f"Trading exit\nTarget {target:.0%}: {sign(n * target - amount - kalshi_taker_fee(n, target))}\n"
                f"Stop {stop:.0%}: {sign(n * stop - amount - kalshi_taker_fee(n, stop))}\n\n"
                f"Diagnosis: {risk}. Entry fee is included in your ${amount:.0f}. Fills can shift."))
            return
        if re.search(r"\d", text) and len(text) < 8:
            await panel(context, cid, "reply", "Send a dollar amount. Example: 100 or 50.50")
            return
        u["pending_calc"] = None

    await panel(context, cid, "search", loading_text(f"🔍 Searching: {text}…", "search"))
    results = await asyncio.to_thread(search_markets, text)
    if not results:
        await panel(context, cid, "here", "No markets found. Try a shorter word.",
                    message=SimpleRef(context, cid, u["panels"]["search"]))
        return
    lines, buttons = [f"Results for {text}\n"], []
    for i, m in enumerate(results[:4], 1):
        t = m.get("ticker")
        market_pool.setdefault(t, m)
        if t not in ticker_first_seen:
            ticker_first_seen[t] = time.time()
        title = ticker_titles[t] = get_display_title(m)
        pick = score_market(m)
        reason = quality_check({**m, "status": m.get("status", "active")}) or (pick and learned_verdict(pick)[1])
        if pick:
            verdict = f"→ Not recommended: {reason}" if reason else f"→ {pick['action']}"
            lines.append(f"{i}. {title}{new_marker(t)}\nCurrent: {pick['price']:.0%}\n{verdict}\n")
        else:
            lines.append(f"{i}. {title}{new_marker(t)}\nNo price\n")
        buttons.append([InlineKeyboardButton(f"📌 {i}", callback_data=f"pin:{cb(t)}"),
                        InlineKeyboardButton("🧮", callback_data=f"calc:{cb(t)}"),
                        InlineKeyboardButton("📋", callback_data=f"proof:{cb(t)}"),
                        InlineKeyboardButton("🔗", url=build_kalshi_url(m))])
    await panel(context, cid, "here", "\n".join(lines)[:4096], InlineKeyboardMarkup(buttons),
                SimpleRef(context, cid, u["panels"]["search"]))
    save_state()


async def picks_of_day(context: ContextTypes.DEFAULT_TYPE = None):
    try:
        await send_digest(context, "day", day_digest)
    except Exception as e:
        logger.error(f"Picks of day failed: {e}")


async def weekly_best(context: ContextTypes.DEFAULT_TYPE = None):
    try:
        await send_digest(context, "week", week_digest)
    except Exception as e:
        logger.error(f"Weekly best failed: {e}")


async def daily_analysis(context: ContextTypes.DEFAULT_TYPE):
    job_runs["daily"] = f"{eastern_now():%m-%d %I:%M %p}"
    if not OWNER_CHAT_ID:
        return
    try:
        markets = list(market_pool.values())
        if not markets:
            await context.bot.send_message(OWNER_CHAT_ID, "📊 Daily Analysis\n\nNo markets in pool.")
            return
        scored = []
        sectors = {}
        for m in markets:
            ticker = m.get("ticker")
            price = get_market_price(m)
            if not ticker or price is None or quality_check(m):
                continue
            title = get_display_title(m)
            close_label, days_left = get_close_info(m)
            pick = make_pick(ticker, title, price, {"1h": None}, float(m.get("volume", 0) or 0), False, days_left=days_left)
            cat = pick.get("category", "other")
            sectors.setdefault(cat, []).append(pick["score"])
            scored.append((pick["score"], title, price, close_label, days_left, pick["strength"]))
        scored.sort(reverse=True)
        lines = ["☀️ GOOD MORNING WORLD ☀️\n"]
        for score, title, price, close_label, days_left, strength in scored[:5]:
            close = f" · {days_left}d" if days_left is not None else ""
            lines.append(f"• {title}\n  {price:.0%} · {strength}{close}")
        await context.bot.send_message(OWNER_CHAT_ID, "\n".join(lines))
    except Exception as e:
        logger.error(f"Daily analysis failed: {e}")


def eastern_now() -> datetime:
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        return datetime.now(timezone(timedelta(hours=-5)))


def in_quiet_hours() -> bool:
    hour = eastern_now().hour
    return hour >= QUIET_START or hour < QUIET_END


def is_snoozed(udata: dict) -> bool:
    until = udata.get("snooze_until")
    try:
        return bool(until) and datetime.fromisoformat(until) > datetime.now(timezone.utc)
    except (TypeError, ValueError):
        return False


def to_float(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def quote(market: dict, side: str) -> float:
    v = market.get(f"yes_{side}_dollars")
    if v is not None:
        return to_float(v)
    return to_float(market.get(f"yes_{side}")) / 100


def is_open(market: dict) -> bool:
    return market.get("status") in ("active", "open")


def cb(ticker: str) -> str:
    if len(ticker) <= 40:
        return ticker
    key = "~" + hashlib.md5(ticker.encode()).hexdigest()[:12]
    ticker_ids[key] = ticker
    return key


def uncb(value: str) -> str:
    return ticker_ids.get(value, value)


def check_kalshi_status() -> str:
    return "up" if kalshi_get("/exchange/status", timeout=6) else "down"


async def refresh_pool(force=False):
    global last_discovery_at
    if not force and market_pool and time.time() - last_discovery_at < 300:
        return
    markets = await asyncio.to_thread(get_entertainment_markets)
    if markets:
        update_pool(markets)
        last_discovery_at = time.time()


def released_title(market: dict) -> Optional[str]:
    text = f"{market.get('title','')} {market.get('ticker','')} {market.get('rules_primary','')}".lower()
    today = eastern_now().date().isoformat()
    for name, date in RELEASED_TITLES.items():
        if name in text and today >= date:
            return date
    return None


def quality_check(market: dict) -> Optional[str]:
    if not is_open(market):
        return "not open"
    bid, ask = quote(market, "bid"), quote(market, "ask")
    if bid <= 0 or ask <= 0:
        return "no two-sided quote"
    price = (bid + ask) / 2
    if price < MIN_PICK_PRICE:
        return "longshot price"
    if price > MAX_PICK_PRICE:
        return "little upside"
    if ask - bid > MAX_SPREAD + 1e-9:
        return "wide spread"
    if to_float(market.get("volume_24h_fp", market.get("volume_24h"))) < MIN_VOLUME_24H:
        return "thin 24h volume"
    if to_float(market.get("open_interest_fp", market.get("open_interest"))) < MIN_OPEN_INTEREST:
        return "low open interest"
    days = get_close_info(market)[1]
    if days is not None and days > MAX_DAYS_OUT:
        return "closes too far out"
    if price < RELEASED_LONGSHOT and released_title(market):
        return "cheap contract on released film"
    return None


def parse_time(raw) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None


def move_points(ticker: str, price: float, minutes: int = 75) -> Optional[float]:
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    old = [p for t, p in price_history.get(ticker, []) if t >= cutoff]
    return (price - old[0]) * 100 if old else None


def record_price(ticker: str, price: float):
    now = datetime.now(timezone.utc)
    hist = price_history.setdefault(ticker, [])
    hist.append((now, price))
    price_history[ticker] = [(t, p) for t, p in hist if now - t < timedelta(days=7)][-700:]


def score_market(market: dict, extra=None) -> Optional[dict]:
    ticker = market.get("ticker", "")
    price = get_market_price(market)
    if price is None:
        return None
    bid, ask = quote(market, "bid"), quote(market, "ask")
    spread = ask - bid if bid and ask else 0.10
    vol24 = to_float(market.get("volume_24h_fp", market.get("volume_24h")))
    total = to_float(market.get("volume_fp", market.get("volume")))
    opened = parse_time(market.get("open_time"))
    age = (datetime.now(timezone.utc) - opened).days if opened and opened.tzinfo else 0
    vol_ratio = min(10.0, max(1.0, vol24 / (total / age))) if age >= 2 and total > 0 else 1.0
    close_label, days_left = get_close_info(market)
    oi = to_float(market.get("open_interest_fp", market.get("open_interest")))
    pick = make_pick(ticker, get_display_title(market), price, {"1h": move_points(ticker, price)}, vol24,
                     bool(opened) and age <= 3, spread, vol_ratio, days_left, {**(extra or {}), "oi": oi})
    pick.update(market=market, close_label=close_label, days_left=days_left, spread=spread)
    return pick


def ranked_picks() -> Tuple[List[dict], Dict[str, int]]:
    picks, rejected = [], {}
    stats = feature_stats()
    for m in list(market_pool.values()):
        reason = quality_check(m)
        if reason:
            rejected[reason] = rejected.get(reason, 0) + 1
            continue
        pick = score_market(m)
        if pick:
            change, block = learned_verdict(pick, stats)
            if block:
                rejected[block] = rejected.get(block, 0) + 1
                record_pick(pick, shadow=True)
                continue
            pick["score"] += change
            picks.append(pick)
    picks.sort(key=lambda p: -p["score"])
    return picks, rejected


def get_series_info(series: str) -> dict:
    if series and series not in series_cache:
        r = kalshi_get(f"/series/{series}", timeout=6)
        if r:
            series_cache[series] = r.json().get("series") or {}
    return series_cache.get(series, {})


def shorten(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"


def market_series(market: dict) -> str:
    return market.get("_series") or market.get("series_ticker") or market.get("ticker", "").split("-")[0]


def evidence_line(market: dict) -> str:
    bid, ask = quote(market, "bid"), quote(market, "ask")
    size = to_float(market.get("yes_ask_size_fp"))
    line = (f"Bid {bid:.0%} / Ask {ask:.0%} · 24h vol {to_float(market.get('volume_24h_fp')):,.0f}"
            f" · OI {to_float(market.get('open_interest_fp')):,.0f}")
    return line + (f" · {size:,.0f} offered at ask" if size else "")


def proof_text(market: dict, series: dict, extra: dict) -> str:
    rules = f"{market.get('rules_primary','')} {market.get('rules_secondary','')}"
    words = sorted({w for w in ("credited", "uncredited", "cameo", "voice", "archival", "speaking") if re.search(rf"\b{w}", rules.lower())})
    sources = "\n".join(f"• {s.get('name','Source')}: {s.get('url','')}" for s in series.get("settlement_sources") or []) or "• Not listed by the API. Check the market page."
    lines = [f"📋 Proof check\n{get_display_title(market)}", evidence_line(market)]
    if extra.get("depth"):
        lines.append(f"Book (top 3 levels): {extra['depth'][0]:,.0f} yes bids / {extra['depth'][1]:,.0f} no bids")
    lines.append(f"\nResolves on (Kalshi’s wording):\n{shorten(market.get('rules_primary'), 900) or 'Not provided'}")
    if market.get("rules_secondary"):
        lines.append(f"\nFine print:\n{shorten(market['rules_secondary'], 900)}")
    if words:
        lines.append(f"\n⚠️ Rules mention: {', '.join(words)}. Read before buying.")
    lines.append(f"\nSettlement sources:\n{sources}")
    if series.get("contract_terms_url"):
        lines.append(f"Contract terms: {series['contract_terms_url']}")
    lines.append("\nCredit/appearance: NOT verified by the bot.")
    if released_title(market):
        lines.append(f"Film is already out ({released_title(market)}). Check official credits or a trade report first.")
    return "\n".join(lines)[:4000]


def news_url(market: dict) -> str:
    query = f"{market.get('yes_sub_title','')} {market.get('title','')} Variety OR \"Hollywood Reporter\""
    return f"https://news.google.com/search?q={requests.utils.quote(query[:150])}"


async def panel(context, cid: str, key: str, text: str, kb=None, message=None):
    ensure_user(cid)
    panels = users[cid].setdefault("panels", {})
    old = panels.get(key)
    if message is not None and (old == message.message_id or key == "here"):
        try:
            await message.edit_text(text, reply_markup=kb)
            return
        except Exception as e:
            if "not modified" in str(e).lower():
                return
    if old:
        try:
            await context.bot.delete_message(cid, old)
        except Exception:
            pass
    sent = await context.bot.send_message(cid, text, reply_markup=kb)
    panels[key] = sent.message_id
    save_state()


def snooze_keyboard() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(f"{h} hours", callback_data=f"snooze:{h}")] for h in (2, 6, 12, 24)]
    rows += [[InlineKeyboardButton("Clear snooze", callback_data="snooze:0")],
             [InlineKeyboardButton("⬅️ Back", callback_data="snooze:back")]]
    return InlineKeyboardMarkup(rows)


def pick_block(pick: dict, number: int) -> str:
    m = pick["market"]
    recommended[pick["ticker"]] = thesis_of(pick)
    record_pick(pick)
    sources = ", ".join(s.get("name", "") for s in get_series_info(market_series(m)).get("settlement_sources") or [])
    close = f"Closes: {pick['close_label']} ({pick['days_left']}d)\n" if pick.get("close_label") else ""
    released = "⚠️ Film is out: confirm credits first\n" if released_title(m) else ""
    new = new_marker(pick["ticker"])
    return (f"{number}. {pick['emoji']} {pick['title']}{new}\n"
            f"Current: {pick['price']:.0%} · {pick['strength']}\n"
            f"{evidence_line(m)}\n{close}"
            f"Rule: {shorten(m.get('rules_primary'), 160) or 'not provided'}\n"
            f"Source: {shorten(sources, 100) or 'see 📋'}\n{released}"
            f"→ {pick['action']}\n")


def pick_row(pick: dict, number: int) -> list:
    t = cb(pick["ticker"])
    return [InlineKeyboardButton(f"📌 {number}", callback_data=f"pin:{t}"),
            InlineKeyboardButton("🧮", callback_data=f"calc:{t}"),
            InlineKeyboardButton("📋", callback_data=f"proof:{t}"),
            InlineKeyboardButton("📰", url=news_url(pick["market"])),
            InlineKeyboardButton("🔗", url=build_kalshi_url(pick["market"]))]


def thesis_of(pick: dict) -> dict:
    m = pick["market"]
    return {"type": pick["pick_type"], "strength": pick["strength"], "reasons": pick["reasons"],
            "price": pick["price"], "spread": pick.get("spread", 0),
            "vol24": to_float(m.get("volume_24h_fp", m.get("volume_24h"))),
            "move": move_points(pick["ticker"], pick["price"]) or 0,
            "at": datetime.now(timezone.utc).isoformat()}


def broken_reasons(thesis: dict, market: dict, price: float) -> List[str]:
    out = []
    bid, ask = quote(market, "bid"), quote(market, "ask")
    spread = ask - bid if bid and ask else 1.0
    if spread > MAX_SPREAD + 1e-9 and thesis.get("spread", 1) <= MAX_SPREAD + 1e-9:
        out.append(f"spread widened ({thesis['spread'] * 100:.0f} → {spread * 100:.0f} pts)" if bid else "buyers have dried up")
    vol, was = to_float(market.get("volume_24h_fp", market.get("volume_24h"))), thesis.get("vol24", 0)
    if was and vol < was * 0.5:
        out.append(f"24h volume fell ({was:,.0f} → {vol:,.0f})")
    move = move_points(market.get("ticker", ""), price)
    if thesis.get("move", 0) >= 3 and move is not None and move <= -3:
        out.append(f"the upward move reversed ({move:+.0f} pts in the last hour)")
    return out


def sell_advice(thesis: dict, entry: float, price: float, peak: float, target: float,
                stop: Optional[float], market: dict) -> Tuple[int, str, str]:
    kind = thesis.get("type", "short_hold")
    name = kind.replace("_", " ")
    broken = broken_reasons(thesis, market, price)
    days = get_close_info(market)[1]
    try:
        age_hours = (datetime.now(timezone.utc) - datetime.fromisoformat(thesis["at"])).total_seconds() / 3600
    except (KeyError, ValueError):
        age_hours = 0
    why = []
    if price >= entry:
        progress = (price - entry) / (target - entry) if target > entry else 0
        level = 3 if progress >= 0.999 else 2 if progress >= 0.8 else 1 if progress >= 0.5 else 0
        if level:
            why.append(f"{min(progress, 9.99):.0%} of the way to the {target:.0%} target")
        gain, best = price - entry, peak - entry
        if target > entry and best >= (target - entry) * 0.5 and gain <= best * 0.5:
            level = max(level, 2)
            why.append(f"gave back over half its gain (peak {peak:.0%})")
        if level and broken:
            level = min(3, level + 1)
        actions = {
            "scalp": ["Hold", "Sell half", "Sell three quarters", "Sell all"],
            "short_hold": ["Hold", "Sell a third", "Sell half", "Sell all"],
            "long_hold": ["Hold", "Sell a quarter", "Sell half", "Sell three quarters, let the rest ride"],
        }
        action = actions.get(kind, actions["short_hold"])[level]
        if level:
            why.append("it was a quick trade, so lock gains early" if kind == "scalp"
                       else "it was a long hold, so keep some for more upside" if kind == "long_hold" and not broken
                       else f"it was a {name}")
    else:
        room = entry - stop if stop is not None else entry * 0.5
        used = (entry - price) / room if room > 0 else 0
        level = 3 if used >= 0.999 else 2 if used >= 0.75 else 1 if used >= 0.5 else 0
        if level:
            why.append(f"{min(used, 9.99):.0%} of the way to the stop" if stop is not None else "large drop from your price")
        if level and (len(broken) >= 2 or (kind == "scalp" and broken)):
            level = min(3, level + 1)
        elif not level and len(broken) >= 2:
            level = 1
        action = ["Hold", "Don’t add more, watch closely", "Sell half", "Sell all"][level]
        level = -level
    if kind == "scalp" and age_hours >= 48 and abs(level) < 2 and price < entry + (target - entry) * 0.5:
        level, action = -2, "Sell half"
        why.append("the quick move it was picked for hasn’t happened in 2 days")
    if level and days is not None and days <= 2:
        why.append(f"closes in {days}d, little time to recover or run")
    if broken:
        why.append("changed since the pick: " + ", ".join(broken))
    elif level:
        why.append("spread and volume still support it")
    return level, action, "; ".join(why)


def position(udata: dict, ticker: str, market: dict, price: float):
    entry = udata.get("pin_entries", {}).get(ticker)
    plan = pin_plan(udata, ticker)
    if entry is None or not plan:
        return None
    state = udata.setdefault("sell_state", {}).setdefault(ticker, {"level": 0, "peak": max(entry, price)})
    state["peak"] = max(state["peak"], price)
    thesis = udata.get("theses", {}).get(ticker, {})
    return state, thesis, sell_advice(thesis, entry, price, state["peak"], plan[0], plan[1], market)


def pin_plan(udata: dict, ticker: str) -> Optional[Tuple[float, float]]:
    custom = udata.get("custom_targets", {}).get(ticker)
    if custom and custom.get("profit") is not None:
        stop = custom.get("stop")
        return custom["profit"] / 100, None if stop is None else stop / 100
    saved = udata.get("pin_targets", {}).get(ticker)
    if saved:
        return tuple(saved)
    entry = udata.get("pin_entries", {}).get(ticker)
    return None if entry is None else get_target_and_stop({"price": entry})


def watch_view(cid: str) -> Tuple[str, InlineKeyboardMarkup]:
    udata = users[cid]
    tickers = sorted(udata.get("watchlist", set()))
    if not tickers:
        return ("🍿 WATCHLIST\n\nNo pins yet.\nTap 📌 on a pick to start.",
                InlineKeyboardMarkup([[InlineKeyboardButton("🍃 Fresh Picks", callback_data="menu:picks")]]))
    lines, buttons = [f"🍿 WATCHLIST\nAlerts on moves of {WATCH_MOVE_POINTS:.0f}+ points\n"], []
    for i, ticker in enumerate(tickers[:12], 1):
        market = market_pool.get(ticker, {})
        price = get_market_price(market) if market else None
        entry = udata.get("pin_entries", {}).get(ticker)
        custom = udata.get("custom_targets", {}).get(ticker)
        arrow = "" if price is None or entry is None or price == entry else (" 🔺" if price > entry else " 🔻")
        close_label, days_left = get_close_info(market) if market else (None, None)
        plan = pin_plan(udata, ticker)
        target = "no target yet"
        if plan:
            stop = f" · stop {plan[1]:.0%}" if plan[1] is not None else ""
            target = f"{'Your' if custom else 'Bot'} target {plan[0]:.0%}{stop}"
        result = f"\nSettled: {market['result'].upper()}" if market.get("result") else ""
        held = position(udata, ticker, market, price) if price is not None else None
        if held and not market.get("result"):
            result = f"\nNow: {held[2][1]}"
        lines.append(f"{i}. {ticker_titles.get(ticker, ticker)}{new_marker(ticker)}\n"
                     f"Current: {'—' if price is None else f'{price:.0%}'}{arrow} · Ent: {'—' if entry is None else f'{entry:.0%}'}\n"
                     + (f"Closes: {close_label} ({days_left}d)\n" if close_label else "")
                     + f"→ {target}{result}\n")
        t = cb(ticker)
        switch = (InlineKeyboardButton(f"Bot’s {i}", callback_data=f"bot:{t}") if custom
                  else InlineKeyboardButton(f"Custom {i}", callback_data=f"custom:{t}"))
        buttons.append([switch, InlineKeyboardButton("🧮", callback_data=f"calc:{t}"),
                        InlineKeyboardButton("🗑️", callback_data=f"unpin:{t}"),
                        InlineKeyboardButton("🔗", url=build_kalshi_url(market or {"ticker": ticker}))])
    if len(tickers) > 12:
        lines.append(f"+{len(tickers) - 12} more (still monitored)")
    buttons.append([InlineKeyboardButton("🔁 Refresh", callback_data="refresh:watch"),
                    InlineKeyboardButton("CLEAR", callback_data="clear:ask")])
    return "\n".join(lines)[:4096], InlineKeyboardMarkup(buttons)


async def check_watchlist(context: ContextTypes.DEFAULT_TYPE = None):
    job_runs["watchlist"] = f"{eastern_now():%m-%d %I:%M %p}"
    if in_quiet_hours():
        return
    cache = {}
    changed = False
    for cid, udata in list(users.items()):
        if is_snoozed(udata) or not udata.get("watchlist"):
            continue
        last = udata.setdefault("watch_last", {})
        done = udata.setdefault("watch_done", [])
        notes, rows, updates, finished, levels = [], [], {}, [], {}
        for ticker in sorted(udata["watchlist"]):
            if ticker in done:
                continue
            if ticker not in cache:
                cache[ticker] = await asyncio.to_thread(refresh_market, ticker)
            m = cache[ticker]
            if not m:
                continue
            title = get_display_title(m) + new_marker(ticker)
            if m.get("result") or m.get("status") in ("closed", "determined", "finalized", "settled"):
                result = f" Result: {m['result'].upper()}" if m.get("result") else ""
                notes.append(f"🏁 {title}\nTrading closed.{result}")
                finished.append(ticker)
                continue
            price = get_market_price(m)
            if price is None:
                continue
            old = last.get(ticker)
            if old is None:
                last[ticker] = old = price
                changed = True
            held = position(udata, ticker, m, price)
            level, action, why = held[2] if held else (0, "Hold", "")
            sent_level = held[0]["level"] if held else 0
            escalated = level != 0 and (level * sent_level <= 0 or abs(level) > abs(sent_level))
            move = (price - old) * 100
            if not escalated and abs(move) < WATCH_MOVE_POINTS - 1e-9:
                continue
            entry = udata.get("pin_entries", {}).get(ticker)
            text = title
            if entry is not None:
                total = round((price - entry) * 100)
                status = "✅ Looking good" if total > 0 else "⚠️ Looking bad" if total < 0 else "➖ Even"
                bid = quote(m, "bid")
                text += (f"\n{status}: {entry:.0%} → {price:.0%} ({total:+d} pts)"
                         f"\nSell now at about: {f'{bid:.0%}' if bid else 'no buyers'}")
            if escalated:
                icon = "💰" if level > 0 else "🛑" if level == -3 else "🔻"
                text += f"\n{icon} Tier {abs(level)} of 3: {action.upper()}\nWhy: {why}\n(Sell sizes are shares of your original position.)"
                levels[ticker] = level
            elif held:
                text += f"\nCurrent call: {action}"
            notes.append(text)
            updates[ticker] = price
            t = cb(ticker)
            rows.append([InlineKeyboardButton(f"🧮 {len(notes)}", callback_data=f"calc:{t}"),
                         InlineKeyboardButton("🔗", url=build_kalshi_url(m))])
            if len(notes) == 5:
                break
        if not notes or not context:
            continue
        rows.append([InlineKeyboardButton("🍿 Watchlist", callback_data="menu:watch")])
        try:
            await context.bot.send_message(cid, "📌 Watchlist update\n\n" + "\n\n".join(notes)[:4000],
                                           reply_markup=InlineKeyboardMarkup(rows[-11:]))
            last.update(updates)
            for ticker, level in levels.items():
                udata["sell_state"][ticker]["level"] = level
            done.extend(finished)
            changed = True
        except Exception as e:
            logger.error(f"Watchlist alert failed: {e}")
    save_state()


def pick_features(pick: dict) -> List[str]:
    price = pick.get("price", 0)
    band = "under 20%" if price < 0.20 else "20-40%" if price < 0.40 else "40-60%" if price < 0.60 else "60%+"
    kind = pick.get("pick_type", "short_hold").replace("_", " ")
    tags = set()
    for r in pick.get("reasons", []):
        tags.add("price move" if "move" in r else "volume spike" if r.startswith("Vol ") else
                 "closing soon" if r.startswith("Closes in") else r.lower())
    feats = [f"type: {kind}", f"price: {band}", f"category: {pick.get('category', 'other')}",
             f"setup: {kind}, {band}, {pick.get('category', 'other')}"]
    return feats + [f"signal: {t}" for t in sorted(tags)]


def record_pick(pick: dict, shadow: bool = False):
    ticker = pick["ticker"]
    open_alerts = learning_state.setdefault("open_alerts", {})
    cutoff = (datetime.now(timezone.utc) - timedelta(days=REPICK_DAYS)).isoformat()
    if ticker in open_alerts or any(r.get("ticker") == ticker and r.get("closed_at", "") > cutoff for r in scored_alerts):
        return
    m = pick.get("market", {})
    target, stop = get_target_and_stop(pick)
    open_alerts[ticker] = {"price": pick["price"], "entry": quote(m, "ask") or pick["price"], "target": target,
                           "stop": stop, "type": pick.get("pick_type"), "features": pick_features(pick),
                           "shadow": shadow, "at": datetime.now(timezone.utc).isoformat()}


def net_return(entry: float, exit_price: float, settled: bool) -> float:
    fee = 0.07 * entry * (1 - entry) + (0 if settled else 0.07 * exit_price * (1 - exit_price))
    return round((exit_price - entry - fee) * 100, 2)


def update_scored():
    open_alerts = learning_state.setdefault("open_alerts", {})
    for ticker, rec in list(open_alerts.items()):
        m = refresh_market(ticker)
        if not m:
            continue
        price, result = get_market_price(m), m.get("result")
        entry = rec.get("entry", rec["price"])
        outcome, exit_price, settled = None, None, False
        if result in ("yes", "no"):
            settled, exit_price = True, 1.0 if result == "yes" else 0.0
            outcome = "WON" if result == "yes" else "LOST"
        elif is_open(m) and price is not None:
            exit_price = quote(m, "bid")
            days = (datetime.now(timezone.utc) - datetime.fromisoformat(rec["at"])).days
            if price >= rec["target"]:
                outcome = "WON"
            elif price <= rec["stop"]:
                outcome = "LOST"
            elif days >= HOLD_DAYS.get(rec.get("type"), 7):
                outcome = "WON" if net_return(entry, exit_price, False) > 0 else "LOST"
        if outcome:
            scored_alerts.append({**rec, "ticker": ticker, "result": outcome,
                                  "return": net_return(entry, exit_price, settled),
                                  "closed_at": datetime.now(timezone.utc).isoformat()})
            open_alerts.pop(ticker)


def feature_stats() -> Dict[str, Tuple[int, int, float]]:
    totals: Dict[str, list] = {}
    for r in scored_alerts[-LEARN_WINDOW:]:
        for f in r.get("features", []):
            t = totals.setdefault(f, [0, 0, 0.0])
            t[0] += 1
            t[1] += r.get("result") == "WON"
            t[2] += r.get("return", 0)
    return {f: (n, w, total / n) for f, (n, w, total) in totals.items()}


def is_bad(n: int, wins: int, avg: float) -> bool:
    return n >= MIN_BLOCK_SAMPLE and avg < 0 and wins / n < 0.35


def learned_verdict(pick: dict, stats=None) -> Tuple[int, Optional[str]]:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=REPICK_DAYS)).isoformat()
    if any(r.get("ticker") == pick["ticker"] and r.get("result") == "LOST" and r.get("closed_at", "") > cutoff
           for r in scored_alerts):
        return 0, "lost on this market recently"
    stats = feature_stats() if stats is None else stats
    change = 0.0
    for f in pick_features(pick):
        n, wins, avg = stats.get(f, (0, 0, 0))
        if f.startswith("setup:") and is_bad(n, wins, avg):
            return 0, "losing setup"
        if n >= MIN_LEARN_SAMPLE:
            change += max(-10, min(4, avg * n / (n + 10)))
    return int(max(-25, min(10, change))), None


def goal_stats() -> List[str]:
    real = [r for r in scored_alerts if not r.get("shadow")]
    n = len(real)
    wins = sum(1 for r in real if r.get("result") == "WON")
    returns = [r["return"] for r in real if "return" in r]
    lines = ["📊 Goal tracker",
             f"Closed: {n}/{UPGRADE_GOAL}",
             f"Hits {wins} · Losses {n - wins} · Hit rate {wins / n:.0%}" if n else "Hit rate: no results yet",
             f"Launch bar ({LAUNCH_GOAL}+ closed at {LAUNCH_HIT_RATE:.0%}+): "
             + ("met" if n >= LAUNCH_GOAL and wins / n >= LAUNCH_HIT_RATE else "not met")]
    if returns:
        lines.append(f"Avg per pick after fees: {sum(returns) / len(returns):+.1f} pts")
    lines.append(f"Open: {sum(1 for r in learning_state.get('open_alerts', {}).values() if not r.get('shadow'))}"
                 f" · Sent today: {alerts_today}")
    scored = sorted((v[2], f, v) for f, v in feature_stats().items() if v[0] >= MIN_LEARN_SAMPLE)
    for avg, f, (count, w, _) in scored[:3]:
        if avg < 0:
            tag = "blocked" if f.startswith("setup:") and is_bad(count, w, avg) else "scored down"
            lines.append(f"Weak ({tag}) {f}: {w}/{count} hits")
    return lines


def welcome_text() -> str:
    return ("🎬 Welcome to Culture Bot\n\n"
            "I scan Kalshi’s entertainment and culture markets for you — actors, movies, awards — and send only the picks that clear a quality bar.\n\n"
            "Here’s what you get:\n"
            "🍃 Fresh Picks — the best 3 markets right now, with the reason, a target price and the source.\n"
            "⭐ Top — today’s single best pick.\n"
            "📊 Digest — a 6-hour movers summary and a weekly best, pullable any time with /digest.\n"
            "🍿 Watchlist — pin any market and I’ll ping you on price moves, target/stop hits and settlement, with tiered sell suggestions.\n"
            "🧮 Calculator — tap the abacus on any pick to see profit/loss for a dollar amount.\n"
            "⚙️ Settings — tune to your style: Busy vs Calm, categories, price bands, holds vs scalps, snooze.\n\n"
            "How to use:\n"
            "• /picks — see today’s picks\n"
            "• /top — the single best one\n"
            "• /digest — pull the latest digest\n"
            "• /watchlist — your pinned markets\n"
            "• /settings — alert filters\n\n"
            "Picks are rule-based, not financial advice. The bot does not verify film credits — tap 📋 on any market to read the rules before buying.\n\n"
            "Welcome aboard.")


def help_text(admin: bool) -> str:
    text = ("❓ Help\n\n"
            "Scans Kalshi entertainment markets and sends picks with a price, a target and the evidence.\n\n"
            "📌 Watchlist alerts\n"
            f"Pinned markets notify you on {WATCH_MOVE_POINTS:.0f}+ point moves, target/stop hits and closing, and suggest selling in 3 tiers, with reasons.\n\n"
            "Pick quality bar\n"
            f"Price {MIN_PICK_PRICE:.0%}–{MAX_PICK_PRICE:.0%}, spread ≤ {MAX_SPREAD * 100:.0f} points, "
            f"24h volume ≥ {MIN_VOLUME_24H:.0f}, open interest ≥ {MIN_OPEN_INTEREST:.0f}.\n\n"
            "Labels\n🔐 Short or long hold\n🔪 Big scalp\n🥄 Small scalp\n🆕 Newly listed market (first 24h)\n\n"
            "Buttons\n📌 pin\n🧮 calculator\n📋 rules, sources and order book\n📰 trade news search\n🔗 Kalshi\n\n"
            "Settings\nBusy = all picks, Calm = strong only. Snooze pauses alerts. "
            "\"All alerts\" resets every filter to the most permissive (any price, any category, all holds, all scalps).\n\n"
            "Digests\n/digest — pull Today (6h movers) or Weekly best at any time.\n\n"
            "The bot does not verify film credits. Check 📋 before buying.\n\n")
    if admin:
        text += ("Admin\n/test — debugger, self-heal and goal tracker\n"
                 "Scheduled digests (owner only): daily 9 AM, weekly 9 AM and 6 PM ET\n\n")
    return text + "Not financial advice."


async def show_help(cid: str, context, message=None):
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🍃 Fresh Picks", callback_data="menu:picks")],
                               [InlineKeyboardButton("🔍 Search", callback_data="menu:search")]])
    await panel(context, cid, "help", loading_text(help_text(is_admin(cid)), "help"), kb, message)


def day_digest() -> Optional[str]:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=6)
    movers = []
    for ticker, m in list(market_pool.items()):
        points = [p for t, p in price_history.get(ticker, []) if t >= cutoff]
        if quality_check(m) or len(points) < 2:
            continue
        move = (points[-1] - points[0]) * 100
        if abs(move) >= 3:
            movers.append((abs(move), get_display_title(m) + new_marker(ticker), points[-1], move))
    if not movers:
        return None
    movers.sort(reverse=True)
    return "📊 PICKS OF THE DAY 📊\n\n" + "\n".join(
        f"• {title}\n  Current: {price:.0%} · {move:+.0f} pts in 6h" for _, title, price, move in movers[:3])


def week_digest() -> Optional[str]:
    ranked, _ = ranked_picks()
    if not ranked:
        return None
    cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    def week_move(p):
        points = [v for t, v in price_history.get(p["ticker"], []) if t >= cutoff]
        return (points[-1] - points[0]) * 100 if len(points) > 1 else 0
    best = max(ranked, key=lambda p: p["score"] + abs(week_move(p)))
    return (f"🏆 WEEKLY BEST 🏆\n\n{best['title']}{new_marker(best['ticker'])}\n\nCurrent: {best['price']:.0%}\n"
            f"Week move: {week_move(best):+.0f} pts\n→ {best['action']}\nWhy: {' • '.join(best['reasons'])}")


async def send_digest(context, key: str, builder, chat_id=None) -> bool:
    cid = chat_id or OWNER_CHAT_ID
    ensure_user(cid)
    if chat_id is None:
        job_runs[key] = f"{eastern_now():%m-%d %I:%M %p}"
        if is_snoozed(users[cid]):
            return False
    text = builder()
    if not text:
        return False
    if chat_id is None and users[cid].get(f"last_{key}") == text:
        return False
    users[cid][f"last_{key}"] = text
    await panel(context, cid, key, text)
    return True


class SimpleRef:
    def __init__(self, context, chat_id, message_id):
        self.context, self.chat_id, self.message_id = context, chat_id, message_id

    async def edit_text(self, text, reply_markup=None):
        await self.context.bot.edit_message_text(text=text, chat_id=self.chat_id,
                                                 message_id=self.message_id, reply_markup=reply_markup)


def self_heal() -> List[str]:
    fixed = []
    conflict_recent = any(any(p in e.lower() for p in CONFLICT_PATTERNS) for e in recent_errors)
    if conflict_recent:
        # Clear conflict from memory so it doesn't repeat forever once fixed
        recent_errors.clear()
        fixed.append(
            "⚠️ Cleared prior conflict notices — if it reappears, another instance is still polling."
        )
    for cid, u in users.items():
        panels = u.get("panels", {})
        if panels:
            seen_ids = set()
            dup = False
            for k, mid in list(panels.items()):
                if mid in seen_ids:
                    dup = True
                seen_ids.add(mid)
            if dup:
                u["panels"] = {}
                fixed.append(f"Cleared duplicate panel ids for {cid}")
    for cid, u in users.items():
        wl = u.get("watchlist", set())
        entries = u.get("pin_entries", {})
        orphans = [t for t in wl if t not in entries]
        if orphans:
            for t in orphans:
                wl.discard(t)
            fixed.append(f"Dropped {len(orphans)} pin(s) with no entry price for {cid}")
    missing = [t for t in market_pool if t not in ticker_titles]
    if missing:
        for t in missing:
            ticker_titles[t] = get_display_title(market_pool[t])
        fixed.append(f"Backfilled {len(missing)} titles")
    stale = [k for k, v in price_history.items() if v and (datetime.now(timezone.utc) - v[-1][0]).days > 14]
    if stale:
        for k in stale:
            price_history.pop(k, None)
        fixed.append(f"Trimmed {len(stale)} stale price histories")
    try:
        if STATE_FILE.exists():
            json.loads(STATE_FILE.read_text())
    except Exception:
        save_state()
        fixed.append("Re-saved corrupt state file")
    now = datetime.now(timezone.utc)
    trimmed = 0
    for cid, times in list(user_alert_counts.items()):
        kept = [t for t in times if now - t < timedelta(hours=1)]
        if len(kept) != len(times):
            trimmed += len(times) - len(kept)
            user_alert_counts[cid] = kept
    if trimmed:
        fixed.append(f"Trimmed {trimmed} stale alert-count entries")
    cutoff = time.time() - 30 * 86400
    pruned = 0
    for k, ts in list(ticker_first_seen.items()):
        if k not in market_pool and ts < cutoff:
            ticker_first_seen.pop(k, None)
            pruned += 1
    if pruned:
        fixed.append(f"Pruned {pruned} old first-seen markers")
    return fixed


def run_self_check(job_names: List[str]) -> List[Tuple[bool, str]]:
    checks = []
    add = lambda ok, label: checks.append((bool(ok), label))
    add(check_kalshi_status() == "up", "Kalshi API reachable")
    conflict_seen = any(any(p in e.lower() for p in CONFLICT_PATTERNS) for e in recent_errors)
    add(not conflict_seen,
        "Single bot instance" if not conflict_seen
        else "⚠️ DUPLICATE INSTANCE — kill the other bot process")
    add(not last_discovery_error, f"Discovery: {last_discovery_error or 'clean'}")
    fails = [name for name, count in series_counts.items() if count < 0]
    if fails:
        add(False, f"Series failed ({len(fails)}): " + ", ".join(fails))
    else:
        add(True, f"All {len(series_counts)} series OK")
    ranked, rejected = ranked_picks()
    add(market_pool, f"Pool: {len(market_pool)} markets")
    add(ranked, f"Quality pass: {len(ranked)}")
    if rejected:
        add(True, "Skipped: " + ", ".join(f"{n} {r}" for r, n in rejected.items()))
    sample = ranked[0]["market"] if ranked else next(iter(market_pool.values()), None)
    if sample:
        add(sample.get("rules_primary"), "Resolution rules readable")
        add(get_series_info(market_series(sample)).get("settlement_sources"), "Settlement source listed")
        add(get_close_info(sample)[0], "Close date readable")
        add(get_extra_signals(sample["ticker"]).get("depth") is not None, "Order book readable")
        add(score_market(sample), "Pick builds")
    probe = {"ticker": "K" * 80, "title": "probe"}
    keyboards = [menu_keyboard(), settings_keyboard({}), snooze_keyboard(), build_alert_keyboard(probe["ticker"], probe)]
    datas = [b.callback_data for k in keyboards for row in k.inline_keyboard for b in row if b.callback_data]
    add(all(d.startswith(CALLBACK_PREFIXES) for d in datas), "Every button has a handler")
    add(all(len(d.encode()) <= 64 for d in datas), "Button data within Telegram limit")
    add(len(help_text(True)) <= 4096, "Help fits in one message")
    add(save_state(), f"State saves to {STATE_FILE}")
    add(not str(STATE_FILE).startswith("/tmp"), "Save file is outside /tmp")
    for job in ("alerts", "watchlist", "daily", "day", "week"):
        add(job in job_names, f"Job {job}: last ran {job_runs.get(job, 'not yet')}")
    add(not recent_errors, f"Recent errors: {len(recent_errors)}"
        + (f" — {dedup_errors()[0][:80]}" if recent_errors else ""))
    return checks


async def on_error(update, context: ContextTypes.DEFAULT_TYPE):
    msg = str(context.error)
    if any(p in msg.lower() for p in CONFLICT_PATTERNS):
        logger.error(
            "🚨 CONFLICT: another bot instance is using the same TELEGRAM_BOT_TOKEN. "
            "Only ONE instance can poll. Suspend the old deploy / kill the other process, then redeploy. "
            f"({msg[:120]})"
        )
        return
    if is_benign_error(msg):
        return
    logger.error(f"Unhandled: {msg}")


def main():
    if not TELEGRAM_BOT_TOKEN or not OWNER_CHAT_ID:
        raise ValueError("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID")
    load_state()
    ensure_user(OWNER_CHAT_ID)
    logger.addHandler(ErrorMemory(level=logging.ERROR))

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    for name, fn in (("start", start), ("menu", menu_cmd), ("picks", picks_cmd), ("watchlist", watchlist_cmd),
                     ("settings", settings_cmd), ("help", help_cmd), ("list", list_cmd),
                     ("top", top_cmd), ("digest", digest_cmd), ("test", test_cmd)):
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))
    app.add_error_handler(on_error)

    try:
        from zoneinfo import ZoneInfo
        eastern = ZoneInfo("America/New_York")
    except Exception:
        eastern = timezone(timedelta(hours=-5))
    jq = app.job_queue
    jq.run_repeating(check_markets_and_alert, interval=CHECK_INTERVAL * 60, first=20, name="alerts")
    jq.run_repeating(check_watchlist, interval=WATCH_INTERVAL_MINUTES * 60, first=60, name="watchlist")
    jq.run_daily(daily_analysis, time=clock(9, 0, tzinfo=eastern), name="daily")
    jq.run_repeating(picks_of_day, interval=6 * 3600, first=6 * 3600, name="day")
    for hour in (9, 18):
        jq.run_daily(weekly_best, time=clock(hour, 0, tzinfo=eastern), name="week")
    logger.info("Culture Bot v5.3 started")
    asyncio.set_event_loop(asyncio.new_event_loop())
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
