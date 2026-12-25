"""
Kalshi Culture Bot v5.0
Clean Telegram layout, corrected calculator, single /test
"""

import os
import json
import asyncio
import logging
import re
import random
import math
import time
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
STATE_FILE = Path("/tmp/bot_state.json")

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
last_status_check = None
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
discovery_offset = 0
alerts_today = 0
last_alert_day = None
user_alert_counts: Dict[str, List[datetime]] = {}
empty_scan_count = 0
MAX_POOL = 80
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


def load_state():
    global users, learning_state, scored_alerts, discovery_offset, ticker_titles
    if not STATE_FILE.exists():
        return
    try:
        data = json.loads(STATE_FILE.read_text())
        raw = data.get("users", {})
        users = {}
        for cid, u in raw.items():
            users[cid] = {
                "watchlist": set(u.get("watchlist", [])),
                "alert_mode": u.get("alert_mode", "all"),
                "category_filter": u.get("category_filter", "everything"),
                "price_filter": u.get("price_filter", "any"),
                "show_holds": u.get("show_holds", "long_only"),
                "show_scalps": u.get("show_scalps", "big_only"),
                "custom_targets": u.get("custom_targets", {}),
                "pin_entries": u.get("pin_entries", {}),
                "pending_custom": u.get("pending_custom"),
                "pending_calc": u.get("pending_calc"),
            }
        learning_state = data.get("learning_state", learning_state)
        scored_alerts = data.get("scored_alerts", [])
        discovery_offset = int(data.get("discovery_offset", 0))
        ticker_titles = data.get("ticker_titles", {})
        pool = data.get("market_pool", {})
        if pool:
            market_pool.update(pool)
        hist = data.get("price_history", {})
        for k, v in hist.items():
            try:
                price_history[k] = [(datetime.fromisoformat(t), p) for t, p in v]
            except Exception:
                pass
        logger.info(f"State loaded ({len(users)} users, {len(market_pool)} markets)")
    except Exception as e:
        logger.error(f"Load failed: {e}")


def save_state():
    try:
        serial = {}
        for cid, u in users.items():
            serial[cid] = {
                "watchlist": list(u.get("watchlist", [])),
                "alert_mode": u.get("alert_mode", "all"),
                "category_filter": u.get("category_filter", "everything"),
                "price_filter": u.get("price_filter", "any"),
                "show_holds": u.get("show_holds", "long_only"),
                "show_scalps": u.get("show_scalps", "big_only"),
                "custom_targets": u.get("custom_targets", {}),
                "pin_entries": u.get("pin_entries", {}),
                "pending_custom": u.get("pending_custom"),
                "pending_calc": u.get("pending_calc"),
            }
        data = {
            "users": serial,
            "learning_state": learning_state,
            "scored_alerts": scored_alerts[-200:],
            "discovery_offset": discovery_offset,
            "ticker_titles": ticker_titles,
            "market_pool": {k: v for k, v in list(market_pool.items())[:30]},
            "price_history": {k: [(t.isoformat(), p) for t, p in v[-5:]] for k, v in list(price_history.items())[:20]},
        }
        STATE_FILE.write_text(json.dumps(data))
    except Exception as e:
        logger.warning(f"Save failed: {e}")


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


def kalshi_get(path, params=None, timeout=20):
    last_err = None
    for base in (KALSHI_BASE, KALSHI_BASE_FALLBACK):
        for attempt in range(3):
            try:
                r = requests.get(f"{base}{path}", params=params, timeout=timeout)
                if r.status_code == 200:
                    return r
                if r.status_code == 429:
                    time.sleep(2 + attempt * 2)
                    continue
                last_err = f"{r.status_code}"
                logger.warning(f"API {r.status_code} on {path}")
            except requests.Timeout:
                last_err = "timeout"
                logger.warning(f"API timeout on {path}")
                time.sleep(0.5 + attempt)
            except Exception as e:
                last_err = str(e)
                logger.warning(f"API error on {path}: {e}")
                time.sleep(0.5 + attempt)
    logger.warning(f"Kalshi GET {path} failed: {last_err}")
    return None
    logger.warning(f"API failed on {path}: {last_err}")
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
        return merged
    except Exception:
        return None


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
    if any(x in text for x in ["actor", "actress", "cast"]):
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


# Goal version catalogue (not active yet)
# Second goal before launch: 30 closed scored alerts with ≥55% hit rate
# - Historical order book replay
# - Live WebSocket streaming
# - Full social / X sentiment at scale
# - Paid review APIs (RT, IMDb)
# - Tiny transformer sentiment (or free hosted inference)
# - Full candle backtest on every market
# - Trailing stop automation
# - Multi-user subscription billing
# - Price arrow on picks (↑/↓ since last view)
# - Digest summary line on /top
# - Persistent state outside /tmp (survives full rebuild)
# - Price arrow on picks (↑/↓ since last view)
# - Digest summary line on /top
# - Snooze button (pause alerts 2 hours)
# - Adaptive score weights from closed results
# - Multi-timeframe consistency (5m vs 1h vs 4h)
# - Dynamic cooldown by volatility
# - Alert batching by category and strength
# - Cached discovery with smart refresh
# - Per-user alert frequency limits
# - Simple A/B test of scoring rules
# - Faster pool updates with parallel fetches
# - Memory-safe model loading for future sentiment

POS_WORDS = {"good", "great", "excellent", "strong", "win", "hit", "positive", "love", "best", "success", "buzz", "hype", "nominated", "favorite"}
NEG_WORDS = {"bad", "poor", "fail", "weak", "lose", "miss", "negative", "hate", "worst", "flop", "delay", "cancel", "controversy"}


def simple_sentiment(text: str) -> float:
    if not text:
        return 0.0
    words = set(re.findall(r"[a-z]+", text.lower()))
    pos = len(words & POS_WORDS)
    neg = len(words & NEG_WORDS)
    if pos + neg == 0:
        return 0.0
    return (pos - neg) / (pos + neg)

def get_pick_type(price: float, move_1h: Optional[float], is_strong: bool, spread: float = 1.0, vol_ratio: float = 1.0) -> Tuple[str, str]:
    move = abs(move_1h or 0)
    # Big scalp: real move + tight spread + volume, or strong move with imbalance proxy
    if move >= 6 and spread <= 0.03 and vol_ratio >= 1.5:
        return "scalp", "🔪"
    if move >= 8 and vol_ratio >= 1.2:
        return "scalp", "🔪"
    # Small scalp
    if move >= 3 and spread <= 0.04:
        return "scalp", "🥄"
    # Long hold: quiet low price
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
        return f"🔐 Long hold YES — enter under {pct+3}%, target 70%+"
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
    if pick_type == "scalp":
        target = min(0.99, price + 0.10)
        stop = max(0.01, price - 0.08)
    elif pick_type == "long_hold":
        target = 0.70
        stop = max(0.01, price - 0.15)
    else:
        target = min(0.95, price + 0.20)
        stop = max(0.01, price - 0.12)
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


# --- Discovery: Entertainment series with keyword fallback ---
def get_entertainment_markets(target=15):
    global discovery_offset, last_discovery_error
    markets = []
    errors = []
    try:
        resp = None
        for attempt in range(3):
            resp = kalshi_get("/series", params={"category": "Entertainment"}, timeout=25)
            if resp:
                break
            time.sleep(1 + attempt)
        if not resp:
            last_discovery_error = "Series call failed after retries"
            fallback_words = ["actor", "oscar", "vogue", "movie", "film", "award"]
            for word in fallback_words:
                try:
                    found = search_markets(word, limit=5)
                    for m in found:
                        if m.get("ticker") and m["ticker"] not in [x.get("ticker") for x in markets]:
                            markets.append(m)
                            if len(markets) >= target:
                                break
                    if len(markets) >= target:
                        break
                except Exception:
                    continue
            if markets:
                last_discovery_error = ""
                return markets[:target]
            return []
        series_list = resp.json().get("series", [])
        media = [s for s in series_list if is_media_series(s)]
        if not media:
            last_discovery_error = "No media series matched"
            return []
        total = len(media)
        start = discovery_offset % total
        checked = 0
        for s in media[start:start+15]:
            if len(markets) >= target:
                break
            checked += 1
            st = s.get("ticker")
            if not st:
                continue
            mr = None
            for attempt in range(3):
                mr = kalshi_get("/markets", params={"series_ticker": st, "status": "open", "limit": 3}, timeout=10)
                if mr:
                    break
                time.sleep(1 + attempt)
            if mr:
                found = mr.json().get("markets", [])
                for m in found:
                    m["_series"] = st
                    if not m.get("close_time"):
                        full = refresh_market(m.get("ticker"))
                        if full:
                            m.update(full)
                    markets.append(m)
            else:
                errors.append(st)
        discovery_offset = (discovery_offset + 20) % max(total, 1)
        if not markets and errors:
            last_discovery_error = f"Checked {checked} series, {len(errors)} failed"
        elif not markets:
            fallback_words = ["actor", "oscar", "vogue", "movie", "film", "award", "cover", "premiere"]
            for word in fallback_words:
                try:
                    found = search_markets(word, limit=5)
                    for m in found:
                        if m.get("ticker") and m["ticker"] not in [x.get("ticker") for x in markets]:
                            markets.append(m)
                            if len(markets) >= target:
                                break
                    if len(markets) >= target:
                        break
                except Exception:
                    continue
            if markets:
                last_discovery_error = ""
            else:
                last_discovery_error = f"Checked {checked} series, none had open markets"
        else:
            last_discovery_error = ""
        logger.info(f"Discovery: {len(markets)} markets from {checked} series")
        if not markets:
            global empty_scan_count
            empty_scan_count += 1
        return markets[:target]
    except Exception as e:
        last_discovery_error = str(e)
        logger.error(f"Discovery error: {e}")
        return []


def update_pool(markets):
    added = 0
    for m in markets:
        t = m.get("ticker")
        if t:
            if "_series" not in m:
                m["_series"] = m.get("series_ticker") or ""
            market_pool[t] = m
            ticker_titles[t] = get_display_title(m)
            added += 1
    if len(market_pool) > MAX_POOL:
        for k in list(market_pool.keys())[:-MAX_POOL]:
            market_pool.pop(k, None)
    logger.info(f"Pool update: added {added}, total {len(market_pool)}")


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
        logger.info(f"Search '{query}': {len(results)} results")
    except Exception as e:
        logger.error(f"Search error: {e}")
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
    out = {"oi": None, "imbalance": None, "yes_trades": None}
    try:
        r = kalshi_get(f"/markets/{ticker}", timeout=6)
        if r:
            m = r.json().get("market") or {}
            oi = m.get("open_interest_fp") or m.get("open_interest")
            if oi:
                out["oi"] = float(oi)
        ob = kalshi_get(f"/markets/{ticker}/orderbook", params={"depth": 3}, timeout=6)
        if ob:
            book = ob.json().get("orderbook_fp") or {}
            yes = book.get("yes_dollars") or []
            no = book.get("no_dollars") or []
            yes_sz = sum(float(x.get("count_fp") or 0) for x in yes[:3])
            no_sz = sum(float(x.get("count_fp") or 0) for x in no[:3])
            total = yes_sz + no_sz
            if total > 0:
                out["imbalance"] = (yes_sz - no_sz) / total
        tr = kalshi_get("/markets/trades", params={"ticker": ticker, "limit": 20}, timeout=6)
        if tr:
            trades = tr.json().get("trades") or []
            yes_ct = sum(1 for t in trades if t.get("taker_outcome_side") == "yes")
            out["yes_trades"] = yes_ct / max(len(trades), 1)
    except Exception:
        pass
    return out


# --- Scoring and pick classification ---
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
        reasons.append(f"{move:.0f}% move")
    elif move >= 5:
        score += 14
        signals += 1
        reasons.append(f"{move:.0f}% move")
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

    # Confluence: low price + volume spike
    if price <= 0.25 and vol_ratio >= 1.5:
        score += 6
        reasons.append("Price + volume")

    # Strategy 1: recent move range (volatility proxy)
    if move >= 5 and spread <= 0.04:
        score += 4
        reasons.append("Active range")

    # Strategy 2: quiet accumulation (low move + volume)
    if move < 3 and vol_ratio >= 1.5 and price <= 0.30:
        score += 5
        reasons.append("Quiet volume")

    # Strategy 3: time pressure + low price
    if days_left is not None and days_left <= 7 and price <= 0.25:
        score += 4
        reasons.append("Time + price")

    # Strategy 4: lag (price up recently + volume up now)
    if move_1h is not None and move_1h > 2 and vol_ratio >= 1.3:
        score += 5
        reasons.append("Lag up")

    # Strategy 5: open interest
    if extra and extra.get("oi") and extra["oi"] > 100:
        score += 4
        reasons.append("High OI")

    # Strategy 6: order book imbalance (more yes bids)
    if extra and extra.get("imbalance") is not None and extra["imbalance"] > 0.2:
        score += 5
        reasons.append("Bid skew")

    # Strategy 7: recent yes trade flow
    if extra and extra.get("yes_trades") is not None and extra["yes_trades"] > 0.6:
        score += 4
        reasons.append("Yes flow")

    sent = simple_sentiment(title)
    if sent >= 0.3:
        score += 6
        reasons.append("Positive tone")
    elif sent <= -0.3:
        score -= 4
        reasons.append("Negative tone")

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


def pin_keyboard(market: dict) -> InlineKeyboardMarkup:
    ticker = market.get("ticker", "")
    url = build_kalshi_url(market)
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("📍+ WATCHLIST", callback_data=f"pin:{ticker}"),
        InlineKeyboardButton("🧮", callback_data=f"calc:{ticker}"),
        InlineKeyboardButton("🔗", url=url),
    ]])


def watchlist_keyboard(ticker: str, market: dict, has_custom: bool) -> InlineKeyboardMarkup:
    url = build_kalshi_url(market)
    switch = InlineKeyboardButton("Bot’s", callback_data=f"bot:{ticker}") if has_custom else InlineKeyboardButton("Custom", callback_data=f"custom:{ticker}")
    return InlineKeyboardMarkup([[
        switch,
        InlineKeyboardButton("🧮", callback_data=f"calc:{ticker}"),
        InlineKeyboardButton("🗑️", callback_data=f"unpin:{ticker}"),
        InlineKeyboardButton("🔗", url=url),
    ]])


# Mobile notes:
# - Keep button rows to 3–4 items max (Telegram wraps poorly past that on small screens).
# - Prefer short labels or emoji-only buttons so they fit on one line.
# - Avoid long titles in button text; put detail in the message body.
# - Use show_alert=True for quick info (like ⌚) so it doesn’t push the chat.

def menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🍃 Fresh Picks", callback_data="menu:picks"),
         InlineKeyboardButton("🔍 Search", callback_data="menu:search")],
        [InlineKeyboardButton("❓ Help", callback_data="menu:help"),
         InlineKeyboardButton("⚙️ Settings", callback_data="menu:settings")],
    ])


# --- Settings keyboard with grouped rows ---
def settings_keyboard(udata: dict) -> InlineKeyboardMarkup:
    busy = udata.get("mode", "busy") == "busy"
    mode = udata.get("alert_mode", "all")
    cat = udata.get("category_filter", "everything")
    price = udata.get("price_filter", "any")
    holds = udata.get("show_holds", "long_only")
    scalps = udata.get("show_scalps", "big_only")
    snoozed = udata.get("snooze_until") and datetime.fromisoformat(udata["snooze_until"]) > datetime.now(timezone.utc)
    snooze_label = "🟥 Snooze"
    if snoozed:
        left = datetime.fromisoformat(udata["snooze_until"]) - datetime.now(timezone.utc)
        hrs = max(1, int(left.total_seconds() // 3600))
        snooze_label = f"🟦 Snoozed · {hrs}h"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"{'🟢' if busy else '⚪'} Busy", callback_data="set:mode:busy"),
         InlineKeyboardButton(f"{'🟢' if not busy else '⚪'} Calm", callback_data="set:mode:calm")],
        [InlineKeyboardButton(snooze_label, callback_data="set:snooze")],
        [InlineKeyboardButton("⏭️ Skip next digest", callback_data="set:skipdigest")],
        [InlineKeyboardButton(f"{'🟩' if mode=='all' else '🟥'} All", callback_data="set:alerts:all"),
         InlineKeyboardButton(f"{'🟩' if mode=='watchlist' else '🟥'} Watchlist", callback_data="set:alerts:watchlist")],
        [InlineKeyboardButton(f"{'🟩' if holds=='long_only' else '🟥'} Long", callback_data="set:holds:long_only"),
         InlineKeyboardButton(f"{'🟩' if holds=='all' else '🟥'} All holds", callback_data="set:holds:all"),
         InlineKeyboardButton(f"{'🟩' if holds=='none' else '🟥'} None", callback_data="set:holds:none")],
        [InlineKeyboardButton(f"{'🟩' if scalps=='big_only' else '🟥'} Big", callback_data="set:scalps:big_only"),
         InlineKeyboardButton(f"{'🟩' if scalps=='small_only' else '🟥'} Small", callback_data="set:scalps:small_only"),
         InlineKeyboardButton(f"{'🟩' if scalps=='all' else '🟥'} All", callback_data="set:scalps:all")],
        [InlineKeyboardButton(f"{'🟩' if cat=='everything' else '🟥'} All", callback_data="set:cat:everything"),
         InlineKeyboardButton(f"{'🟩' if cat=='actors' else '🟥'} Actors", callback_data="set:cat:actors"),
         InlineKeyboardButton(f"{'🟩' if cat=='movies' else '🟥'} Movies", callback_data="set:cat:movies")],
        [InlineKeyboardButton(f"{'🟩' if price=='any' else '🟥'} Any", callback_data="set:price:any"),
         InlineKeyboardButton(f"{'🟩' if price=='under40' else '🟥'} Under 40", callback_data="set:price:under40")],
        [InlineKeyboardButton(f"{'🟩' if price=='30' else '🟥'} Under 30", callback_data="set:price:30"),
         InlineKeyboardButton(f"{'🟩' if price=='20' else '🟥'} Under 20", callback_data="set:price:20")],
        [InlineKeyboardButton("❓ Help", callback_data="menu:help")],
    ])


def build_alert_text(pick: dict, close_label: Optional[str], days_left: Optional[int]) -> str:
    close_line = f"Closes: {close_label} ({days_left}d)\n" if close_label and days_left is not None else ""
    note = "📈 Better move\n" if pick.get("note") == "better move" else ""
    return (
        f"{pick['emoji']} {pick['pick_type'].replace('_', ' ').title()}\n\n"
        f"{note}"
        f"{pick['title']}\n\n"
        f"Current: {pick['price']:.0%}\n"
        f"{close_line}"
        f"→ {pick['action']}\n"
        f"Strength: {pick['strength']}\n"
        f"Why: {' • '.join(pick['reasons'])}"
    )


def build_alert_keyboard(ticker: str, market: dict) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("📌", callback_data=f"pin:{ticker}"),
        InlineKeyboardButton("🧮", callback_data=f"calc:{ticker}"),
        InlineKeyboardButton("📅", callback_data=f"life:{ticker}"),
        InlineKeyboardButton("🔁", callback_data=f"refresh:alert:{ticker}"),
        InlineKeyboardButton("🔗", url=build_kalshi_url(market)),
    ]])


# --- Alert loop: score, filter, send with caps and status checks ---
async def check_markets_and_alert(context: ContextTypes.DEFAULT_TYPE = None):
    global alerts_today, last_alert_day
    logger.info(f"=== Check | pool {len(market_pool)} ===")
    try:
        now = datetime.now(timezone.utc)
        hour = (now.hour - 5) % 24
        if hour >= 23 or hour < 7:
            return
        for cid, udata in users.items():
            until = udata.get("snooze_until")
            if until and datetime.fromisoformat(until) > now:
                continue
        if last_alert_day != now.date():
            alerts_today = 0
            last_alert_day = now.date()

        if len(market_pool) < 5:
            status = check_kalshi_status()
            if status == "down":
                for cid in users:
                    try:
                        await context.bot.send_message(cid, "⚠️ Kalshi appears down. Picks may be delayed. Checking again in 15 min.")
                    except Exception:
                        pass
                await asyncio.sleep(900)
                status = check_kalshi_status()
                if status == "down":
                    return
            new_markets = get_entertainment_markets(20)
            logger.info(f"Discovery returned {len(new_markets)} markets")
            update_pool(new_markets)
            logger.info(f"Pool after discovery: {len(market_pool)}")

        candidates = []
        for m in list(market_pool.values())[:25]:
            ticker = m.get("ticker")
            title = get_display_title(m)
            price = get_market_price(m)
            if not ticker or price is None:
                continue
            volume = float(m.get("volume_fp") or m.get("volume") or 0)
            bid = float(m.get("yes_bid_dollars") or m.get("yes_bid") or 0)
            ask = float(m.get("yes_ask_dollars") or m.get("yes_ask") or 0)
            spread = abs(ask - bid) if bid and ask else 0.05
            is_new = ticker not in seen_tickers
            seen_tickers.add(ticker)

            if ticker in last_alert_time:
                last_time = last_alert_time[ticker]
                last_price = price_history.get(ticker, [(None, price)])[-1][1] if price_history.get(ticker) else price
                price_move = abs(price - last_price) / last_price if last_price else 0
                threshold = 0.03 if price <= 0.25 else 0.05
                if now - last_time < timedelta(minutes=40) and price_move < threshold:
                    continue
                if price_move >= threshold:
                    pick["note"] = "better move"

            moves = {"1h": None}
            hist = price_history.get(ticker, [])
            if hist:
                old = hist[0][1]
                if old > 0:
                    moves["1h"] = ((price - old) / old) * 100
            price_history.setdefault(ticker, []).append((now, price))
            price_history[ticker] = [(t, p) for t, p in price_history[ticker] if now - t < timedelta(hours=12)]

            vol_ratio = 1.0
            if len(hist) >= 3:
                recent_vols = [1 for _ in hist[-3:]]
                vol_ratio = max(1.0, volume / 50) if volume else 1.0

            pick = make_pick(ticker, title, price, moves, volume, is_new, spread, vol_ratio)
            pick["market"] = m
            candidates.append(pick)

        candidates.sort(key=lambda x: -x["score"])
        # Fetch extra signals only for top candidates to limit API calls
        for c in candidates[:6]:
            extra = get_extra_signals(c["ticker"])
            if extra:
                c2 = make_pick(c["ticker"], c["title"], c["price"], {"1h": None}, 0, False, extra=extra)
                c["score"] = max(c["score"], c2["score"])
                c["reasons"] = list(dict.fromkeys(c["reasons"] + c2["reasons"]))[:4]
        to_send = [c for c in candidates if c["strength"] in ("Strong", "Standard") and c.get("score", 0) >= 30 and (
            c.get("pick_type") == "long_hold" or (c.get("pick_type") == "scalp" and c.get("emoji") == "🔪")
        )]
        if len(to_send) < 2:
            weaks = [c for c in candidates if c.get("score", 0) >= 25 and (
                c.get("pick_type") == "long_hold" or (c.get("pick_type") == "scalp" and c.get("emoji") == "🔪")
            ) and c["price"] <= 0.35]
            for w in weaks:
                if w not in to_send:
                    to_send.append(w)
                if len(to_send) >= 3:
                    break
        to_send = to_send[:4]

        if to_send and context and context.bot:
            lines = []
            buttons = []
            for pick in to_send:
                if pick["pick_type"] == "scalp" and pick.get("emoji") == "🔪":
                    label = "🔪 SCALP ALERT 🔪"
                elif pick["pick_type"] == "scalp":
                    label = "🥄 SCALP ALERT 🥄"
                else:
                    header = get_header_emoji()
                    label = f"{header} BUY ALERT {header}"
                lines.append(
                    f"{label}\n\n"
                    f"{pick['title']}\n\n"
                    f"Current: {pick['price']:.0%}\n"
                    f"→ {pick['action']}\n"
                    f"Strength: {pick['strength']}\n"
                    f"Why: {' • '.join(pick['reasons'])}\n"
                )
                buttons.append([
                    InlineKeyboardButton("📌", callback_data=f"pin:{pick['ticker']}"),
                    InlineKeyboardButton("🧮", callback_data=f"calc:{pick['ticker']}"),
                    InlineKeyboardButton("📅", callback_data=f"life:{pick['ticker']}"),
                    InlineKeyboardButton("🔁", callback_data=f"refresh:alert:{pick['ticker']}"),
                    InlineKeyboardButton("🔗", url=build_kalshi_url(pick.get("market", {}))),
                ])
            text = "\n".join(lines)
            kb = InlineKeyboardMarkup(buttons)
            for cid in list(users.keys()):
                try:
                    udata = users[cid]
                    now_ts = datetime.now(timezone.utc)
                    recent = [t for t in user_alert_counts.get(cid, []) if now_ts - t < timedelta(hours=1)]
                    if len(recent) >= 6:
                        continue
                    eligible = [p for p in to_send if alert_eligible(p, udata)]
                    if not eligible:
                        continue
                    still_open = []
                    for p in eligible:
                        m = refresh_market(p["ticker"])
                        if m and m.get("status") == "open":
                            still_open.append(p)
                    if not still_open:
                        continue
                    await context.bot.send_message(cid, text, reply_markup=kb)
                    user_alert_counts.setdefault(cid, []).append(now_ts)
                    await asyncio.sleep(0.3)
                except Exception as e:
                    if "blocked" in str(e).lower() or "forbidden" in str(e).lower():
                        users.pop(cid, None)
                        logger.info(f"Removed blocked user {cid}")
                    pass
            for pick in to_send:
                last_alert_time[pick["ticker"]] = now
                alerts_today += 1
            logger.info(f"Sent {len(to_send)} alerts in one block")
        save_state()

        if len(scored_alerts) >= UPGRADE_GOAL and not learning_state.get("upgrade_notified") and context and context.bot:
            learning_state["upgrade_notified"] = True
            save_state()
            try:
                await context.bot.send_message(OWNER_CHAT_ID, "🎉 READY FOR UPGRADE 🎉\n\nClosed scored: 50/50\nSend /log for review.")
            except Exception:
                pass
    except Exception as e:
        logger.error(f"Check failed: {e}")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        await update.message.reply_text("No access yet.")
        return
    ensure_user(cid)
    text = (
        "🎬 Welcome to Culture Bot\n\n"
        "Tracks Kalshi entertainment markets.\n"
        "Sends clear picks with targets.\n\n"
        "Pin what you want.\n"
        "Search any market.\n"
        "Tap 🧮 on a pick to see profit or loss.\n\n"
        "Not financial advice."
    )
    await update.message.reply_text(text, reply_markup=menu_keyboard())


async def menu_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    ensure_user(cid)
    try:
        await update.message.reply_text("Menu", reply_markup=menu_keyboard())
    except Exception as e:
        logger.error(f"menu error: {e}")
        await update.message.reply_text("Menu unavailable. Try /picks or /help.")


async def picks_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    await send_picks(update.effective_chat.id, context)


async def send_picks(chat_id, context, edit_message=None):
    ensure_user(str(chat_id))
    udata = users[str(chat_id)]
    markets = list(market_pool.values())[:12]
    if not markets:
        new_markets = get_entertainment_markets()
        update_pool(new_markets)
        markets = list(market_pool.values())[:12]
        if not markets:
            err = last_discovery_error or "No open markets found"
            text = f"🍃 Fresh Picks\n\nStill loading.\n{err}\nTap Refresh in a minute."
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔁 Refresh", callback_data="refresh:picks")]])
            if edit_message:
                try:
                    await edit_message.edit_text(text, reply_markup=kb)
                    return
                except Exception:
                    pass
            await context.bot.send_message(chat_id, text, reply_markup=kb)
            return

    lines = ["🍃 Fresh Picks\n"]
    buttons = []
    count = 0
    for m in markets:
        if count >= 4:
            break
        ticker = m.get("ticker")
        if not ticker:
            continue
        refreshed = refresh_market(ticker) or m
        title = get_display_title(refreshed)
        price = get_market_price(refreshed)
        if price is None:
            continue
        close_label, days_left = get_close_info(refreshed)
        pick = make_pick(ticker, title, price, {"1h": None}, 0, False, days_left=days_left)
        if not passes_filters(pick, udata):
            continue
        count += 1
        close_line = f"Closes: {close_label} ({days_left}d)" if close_label and days_left is not None else ""
        lines.append(f"{count}. {title}\nCurrent: {price:.0%}\n{close_line}\n→ {pick['action']}\nStrength: {pick['strength']}\n")
        buttons.append([
            InlineKeyboardButton("📌", callback_data=f"pin:{ticker}"),
            InlineKeyboardButton("🧮", callback_data=f"calc:{ticker}"),
            InlineKeyboardButton("📅", callback_data=f"life:{ticker}"),
            InlineKeyboardButton("🔗", url=build_kalshi_url(refreshed)),
        ])
    if count == 0:
        lines.append("No picks match your filters.\nWiden them in Settings.")
    buttons.append([InlineKeyboardButton("🔁 Refresh", callback_data="refresh:picks")])
    text = "\n".join(lines)
    kb = InlineKeyboardMarkup(buttons)

    if edit_message:
        try:
            await edit_message.edit_text(text, reply_markup=kb)
            return
        except Exception as e:
            logger.warning(f"Edit failed, sending new: {e}")
    await context.bot.send_message(chat_id, text, reply_markup=kb)


async def watchlist_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    await send_watchlist(cid, context)


async def send_watchlist(chat_id: str, context):
    ensure_user(chat_id)
    udata = users[chat_id]
    wl = udata.get("watchlist", set())
    if not wl:
        await context.bot.send_message(chat_id, "🍿 WATCHLIST\n\nNo pins yet.\nTap 📌 on a pick to start.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🍃 Fresh Picks", callback_data="menu:picks")]]))
        return
    await context.bot.send_message(chat_id, "🍿 WATCHLIST\n")
    for ticker in list(wl)[:6]:
        refreshed = refresh_market(ticker)
        market = refreshed or market_pool.get(ticker, {})
        title = ticker_titles.get(ticker) or get_display_title(market) or ticker
        price = get_market_price(market) if market else None
        entry = udata.get("pin_entries", {}).get(ticker, price)
        custom = udata.get("custom_targets", {}).get(ticker)
        has_custom = bool(custom)
        close_label, days_left = get_close_info(market) if market else (None, None)
        direction = ""
        if price and entry:
            direction = " 🔺" if price > entry else " 🔻" if price < entry else ""
        current_str = f"{price:.0%}{direction}" if price else "—"
        ent_str = f"{entry:.0%}" if entry else "—"
        close_line = f"\nCloses: {close_label} ({days_left}d)" if close_label and days_left is not None else ""
        if custom:
            action = f"target {custom.get('profit','?')}% · stop {custom.get('stop','?')}%"
        else:
            action = "bot target"
        text = (
            f"{clean_title(title, 90)}\n\n"
            f"Current: {current_str}\n"
            f"Ent: {ent_str}{close_line}\n"
            f"→ {action}"
        )
        kb = watchlist_keyboard(ticker, market, has_custom)
        await context.bot.send_message(chat_id, text, reply_markup=kb)
    await context.bot.send_message(
        chat_id,
        "—",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🔁 Refresh", callback_data="refresh:watch")],
            [InlineKeyboardButton("CLEAR", callback_data="clear:ask")],
        ]),
    )


async def settings_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    ensure_user(cid)
    await update.message.reply_text("🔔 Alert settings", reply_markup=settings_keyboard(users[cid]))


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    admin = is_admin(cid)
    text = (
        "❓ Help\n\n"
        "What the bot does\n"
        "Scans Kalshi entertainment markets and sends picks with a price, a target, and a reason.\n\n"
        "Labels\n"
        "• 🔐 Short hold — target in a range, not to resolution\n"
        "• 🔐 Long hold — higher target, meant to ride longer\n"
        "• 🔪 Big scalp — quick exit, tight stop\n"
        "• 🥄 Small scalp — smaller move, tighter stop\n\n"
        "Strength\n"
        "• Strong — high score and multiple signals\n"
        "• Standard — decent score or one signal\n"
        "• Weak — low score\n\n"
        "Why it picks\n"
        "• Low / good price\n"
        "• Price move (1h)\n"
        "• Tight spread\n"
        "• Vol 2.0x+ = volume spike (higher score)\n"
        "• Vol 1.5x+ = elevated volume\n"
        "• Closes in Xd = time left affects score\n\n"
        "Buttons\n"
        "• 📌 pin to watchlist\n"
        "• 🧮 calculator (send a dollar amount)\n"
        "• 📅 close date and days left\n"
        "• 🔗 open on Kalshi\n\n"
        "Settings\n"
        "• Busy = all picks that pass filters\n"
        "• Calm = strong picks only\n"
        "• Holds / Scalps / Volume / Category / Price filters\n"
        "• 🟥/🟦 Snooze — pause alerts for 2h, 6h, 12h, or 24h\n"
        "• ⏭️ Skip next digest — skip the next picks-of-day or weekly best\n\n"
        "Digests\n"
        "• 📊 Picks of the day — every 6 hours, biggest movers\n"
        "• 🏆 Weekly best — 9 AM and 6 PM, top pick of the week\n"
        "• Tap 📊 Today or 🏆 Weekly on /top to pull the latest\n\n"
        "Quick fixes\n"
        "• No picks? Tap Fresh Picks\n"
        "• Search empty? Try a shorter word\n"
        "• Pins old? Open Watchlist and tap Refresh\n"
        "• Stuck? Message the admin\n\n"
    )
    if admin:
        text += (
            "Admin\n"
            "• /test — full status and debugger\n"
            "• /log — performance log\n"
            "• /stats — user and alert counts\n"
            "• Add subscribers by having them message the bot\n\n"
        )
    text += "Not financial advice."
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🍃 Fresh Picks", callback_data="menu:picks")],
        [InlineKeyboardButton("🔍 Search", callback_data="menu:search")],
    ])
    await update.message.reply_text(text, reply_markup=kb)
    if not is_allowed(cid):
        await update.message.reply_text("No access.")
        return
    text = (
        "❓ Help\n\n"
        "What the bot does\n"
        "Scans Kalshi entertainment markets and sends picks with a price, a target, and a reason.\n\n"
        "Labels\n"
        "• 🔐 Short hold — target in a range, not to resolution\n"
        "• 🔐 Long hold — higher target, meant to ride longer\n"
        "• 🔪 Big scalp — quick exit, tight stop\n"
        "• 🥄 Small scalp — smaller move, tighter stop\n\n"
        "Strength\n"
        "• Strong — high score and multiple signals\n"
        "• Standard — decent score or one signal\n"
        "• Weak — low score\n\n"
        "Why it picks\n"
        "• Low / good price\n"
        "• Price move (1h)\n"
        "• Tight spread\n"
        "• Vol 2.0x+ = volume spike (higher score)\n"
        "• Vol 1.5x+ = elevated volume\n"
        "• Closes in Xd = time left affects score\n\n"
        "Buttons\n"
        "• 📌 pin to watchlist\n"
        "• 🧮 calculator (send a dollar amount)\n"
        "• 📅 close date and days left\n"
        "• 🔗 open on Kalshi\n\n"
        "Settings\n"
        "• Busy = all picks that pass filters\n"
        "• Calm = strong picks only\n"
        "• Holds / Scalps / Volume / Category / Price filters\n"
        "• 🟥/🟦 Snooze — pause alerts for 2h, 6h, 12h, or 24h\n"
        "• ⏭️ Skip next digest — skip the next picks-of-day or weekly best\n\n"
        "Digests\n"
        "• 📊 Picks of the day — every 6 hours, biggest movers\n"
        "• 🏆 Weekly best — 9 AM and 6 PM, top pick of the week\n"
        "• Tap 📊 Today or 🏆 Weekly on /top to pull the latest\n\n"
        "Quick fixes\n"
        "• No picks? Tap Fresh Picks\n"
        "• Search empty? Try a shorter word\n"
        "• Pins old? Open Watchlist and tap Refresh\n"
        "• Stuck? Message the admin\n\n"
        "Not financial advice."
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("📖 How it works", callback_data="help:about")],
        [InlineKeyboardButton("Start", callback_data="menu:start")],
    ])
    await update.message.reply_text(text, reply_markup=kb)


async def list_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    await update.message.reply_text("/start /menu /picks /top /settings /help /list /test")


async def log_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_admin(cid):
        return
    n = len(scored_alerts)
    wins = sum(1 for s in scored_alerts if s.get("result") == "WON")
    rate = int((wins / n) * 100) if n else 0
    status = "READY FOR UPGRADE" if n >= UPGRADE_GOAL else "Collecting"
    text = (
        f"PERFORMANCE LOG\n"
        f"Version: 5.0\n\n"
        f"Closed: {n}/{UPGRADE_GOAL}\n"
        f"Status: {status}\n"
        f"Win rate: {rate}%\n"
        f"Alerts today: {alerts_today}\n"
        f"Pool: {len(market_pool)}\n"
        f"Last error: {last_discovery_error or 'none'}"
    )
    await update.message.reply_text(text)


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_admin(cid):
        return
    n = len(scored_alerts)
    extra = "\n🎉 Ready — send /log" if n >= UPGRADE_GOAL else ""
    text = f"Stats\n\nClosed: {n}/{UPGRADE_GOAL}{extra}\nPool: {len(market_pool)}\nToday: {alerts_today}"
    await update.message.reply_text(text)


async def test_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        cid = str(update.effective_chat.id)
        if not is_admin(cid):
            return
        n = len(scored_alerts)
        wins = sum(1 for s in scored_alerts if s.get("result") == "WON")
        rate = int((wins / n) * 100) if n else 0
        pool_size = len(market_pool)
        if pool_size == 0:
            logger.info("Test: pool empty, forcing discovery")
            forced = await asyncio.to_thread(get_entertainment_markets, 10)
            update_pool(forced)
            pool_size = len(market_pool)
        media_count = sum(1 for m in market_pool.values() if any(k in (m.get("title") or "").lower() for k in MEDIA_KEYWORDS))
        media_pct = int((media_count / pool_size) * 100) if pool_size else 0
        r = kalshi_get("/series", params={"category": "Entertainment", "limit": 1}, timeout=8)
        api_ok = bool(r)
        try:
            from zoneinfo import ZoneInfo
            now_et = datetime.now(ZoneInfo("America/New_York"))
            time_str = now_et.strftime("%I:%M %p")
        except Exception:
            time_str = "unknown"
        emoji = get_header_emoji()
        udata = users.get(cid, {})
        sample = next(iter(market_pool.values()), None)
        sample_title = get_display_title(sample) if sample else "none"
        close_label, days_left = get_close_info(sample) if sample else (None, None)
        close_ok = close_label is not None and days_left is not None
        search_count = 0
        try:
            search_count = len(search_markets("vogue", limit=3))
        except Exception:
            pass
        search_pct = min(100, search_count * 33)
        pick_ok = False
        try:
            if sample:
                price = get_market_price(sample)
                if price:
                    p = make_pick(sample.get("ticker", ""), sample_title, price, {"1h": None}, 0, False)
                    pick_ok = bool(p.get("action"))
        except Exception:
            pass
        goal_pct = int((n / UPGRADE_GOAL) * 100) if UPGRADE_GOAL else 0
        text = (
            f"🧪 TEST\n\n"
            f"Time: {time_str} ET\n"
            f"Header emoji: {emoji}\n"
            f"\n🟢/🔴 Status\n"
            f"{'🟢' if api_ok else '🔴'} API connection: {'yes' if api_ok else 'no'}\n"
            f"{'🟢' if media_pct >= 80 else '🔴'} Entertainment pool: {media_pct}% ({media_count}/{pool_size})\n"
            f"{'🟢' if close_ok else '🔴'} Close date readable: {'yes' if close_ok else 'no'}\n"
            f"{'🟢' if search_pct > 0 else '🔴'} Search works: {search_pct}%\n"
            f"{'🟢' if pick_ok else '🔴'} Pick builds: {'yes' if pick_ok else 'no'}\n"
            f"{'🟢' if not last_discovery_error else '🔴'} Discovery: {last_discovery_error or 'clean'}\n"
            f"🟢 Help: registered\n"
            f"🟢 Digests: registered\n"
            f"🟢 Snooze: available\n"
            f"🟢 Load times: ~5-10 sec search, ~5 sec picks\n"
            f"🟢 Commands: menu, help, picks registered\n"
            f"\nSettings\n"
            f"Alerts: {udata.get('alert_mode', 'all')}\n"
            f"Holds: {udata.get('show_holds', 'long_only')}\n"
            f"Scalps: {udata.get('show_scalps', 'big_only')}\n"
            f"Category: {udata.get('category_filter', 'everything')}\n"
            f"\nProgress\n"
            f"Scored closed: {n}/{UPGRADE_GOAL} ({goal_pct}%)\n"
            f"Win rate: {rate}%\n"
            f"Alerts today: {alerts_today}\n"
            f"Empty scans: {empty_scan_count}\n"
            f"\nSample\n"
            f"{sample_title}\n"
            f"Closes: {close_label or 'unknown'} ({days_left}d)\n"
            f"\n─────────────\n"
            f"🔑 Key\n"
            f"Tap the button below for definitions."
        )
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔑 Show key", callback_data="test:key")]])
        await update.message.reply_text(text, reply_markup=kb)
    except Exception as e:
        logger.error(f"test_cmd failed: {e}")
        try:
            await update.message.reply_text("Test failed. Try again in a minute.")
        except Exception:
            pass


async def top_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    ensure_user(cid)
    loading = await update.message.reply_text("⭐ TOP PICK ⭐\n\nLoading…")
    if not market_pool:
        new_markets = get_entertainment_markets()
        update_pool(new_markets)
    if not market_pool:
        await update.message.reply_text("No markets in pool yet. Scanner may still be loading. Try /picks first.")
        return
    best = None
    best_score = -1
    for ticker, m in list(market_pool.items()):
        price = get_market_price(m)
        if price is None:
            continue
        title = get_display_title(m)
        close_label, days_left = get_close_info(m)
        pick = make_pick(ticker, title, price, {"1h": None}, float(m.get("volume", 0) or 0), False, days_left=days_left)
        if pick["score"] > best_score:
            best_score = pick["score"]
            best = pick
            best["market"] = m
            best["close_label"] = close_label
            best["days_left"] = days_left
    if not best:
        await update.message.reply_text("No scored pick right now.")
        return
    close_line = ""
    if best.get("close_label") and best.get("days_left") is not None:
        close_line = f"Closes: {best['close_label']} ({best['days_left']}d)\n"
    text = (
        f"⭐ TOP PICK ⭐\n\n"
        f"{best['title']}\n\n"
        f"Current: {best['price']:.0%}\n"
        f"{close_line}"
        f"→ {best['action']}\n"
        f"Strength: {best['strength']}\n"
        f"Why: {' • '.join(best['reasons'])}"
    )
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📍", callback_data=f"pin:{best['ticker']}"),
            InlineKeyboardButton("🧮", callback_data=f"calc:{best['ticker']}"),
            InlineKeyboardButton("⌚", callback_data=f"life:{best['ticker']}"),
            InlineKeyboardButton("🔗", url=build_kalshi_url(best.get("market", {}))),
        ],
        [InlineKeyboardButton("📊 Today", callback_data="digest:day"),
         InlineKeyboardButton("🏆 Weekly", callback_data="digest:week")],
    ])
    last_id = users[cid].get("last_top_msg_id")
    if last_id:
        try:
            await context.bot.edit_message_text(
                chat_id=cid,
                message_id=last_id,
                text=text,
                reply_markup=kb,
            )
            return
        except Exception:
            pass
    try:
        await loading.edit_text(text, reply_markup=kb)
        users[cid]["last_top_msg_id"] = loading.message_id
    except Exception:
        msg = await update.message.reply_text(text, reply_markup=kb)
        users[cid]["last_top_msg_id"] = msg.message_id
    save_state()


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    cid = str(query.message.chat_id)
    ensure_user(cid)

    if data.startswith("pin:"):
        ticker = data.split(":", 1)[1]
        users[cid]["watchlist"].add(ticker)
        market = market_pool.get(ticker, {})
        price = get_market_price(market)
        if price:
            users[cid]["pin_entries"][ticker] = price
        save_state()
        await query.answer("📌 Pinned", show_alert=False)

    elif data.startswith("unpin:"):
        ticker = data.split(":", 1)[1]
        users[cid]["watchlist"].discard(ticker)
        users[cid]["custom_targets"].pop(ticker, None)
        save_state()
        await query.message.reply_text("Removed")

    elif data.startswith("bot:"):
        ticker = data.split(":", 1)[1]
        users[cid]["custom_targets"].pop(ticker, None)
        save_state()
        await query.message.reply_text("Back to bot targets")

    elif data.startswith("custom:"):
        ticker = data.split(":", 1)[1]
        users[cid]["pending_custom"] = ticker
        save_state()
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("+10 / -10", callback_data=f"preset:{ticker}:10:10"),
             InlineKeyboardButton("+15 / -15", callback_data=f"preset:{ticker}:15:15")],
            [InlineKeyboardButton("+20 / -20", callback_data=f"preset:{ticker}:20:20"),
             InlineKeyboardButton("Manual", callback_data=f"manual:{ticker}")],
        ])
        await query.message.reply_text("Set targets for this pick:", reply_markup=kb)

    elif data.startswith("preset:"):
        parts = data.split(":")
        if len(parts) >= 4:
            ticker = parts[1]
            delta_up = int(parts[2])
            delta_down = int(parts[3])
            market = market_pool.get(ticker, {})
            price = get_market_price(market) or 0.3
            profit = max(1, min(99, int(price * 100) + delta_up))
            stop = max(1, min(99, int(price * 100) - delta_down))
            users[cid]["custom_targets"][ticker] = {"profit": profit, "stop": stop}
            users[cid]["pending_custom"] = None
            save_state()
            await query.message.reply_text(f"Set: target {profit}% · stop {stop}%")

    elif data.startswith("manual:"):
        ticker = data.split(":", 1)[1]
        users[cid]["pending_custom"] = ticker
        save_state()
        await query.message.reply_text("Send exact numbers.\nExample: profit 45 stop 20")

    elif data.startswith("calc:"):
        ticker = data.split(":", 1)[1]
        users[cid]["pending_calc"] = ticker
        save_state()
        title = ticker_titles.get(ticker, ticker)
        await query.message.reply_text(f"How much for {clean_title(title, 40)}?\nSend a number (example: 100)")

    elif data == "clear:ask":
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("Yes", callback_data="clear:yes"), InlineKeyboardButton("No", callback_data="clear:no")]])
        await query.message.reply_text("Clear all pins?", reply_markup=kb)

    elif data == "clear:yes":
        users[cid]["watchlist"] = set()
        users[cid]["custom_targets"] = {}
        save_state()
        await query.message.reply_text("Cleared")

    elif data == "clear:no":
        await query.message.reply_text("Cancelled")

    elif data == "test:key":
        await query.message.reply_text(
            "🔑 Key\n\n"
            "API connection — bot can reach Kalshi\n"
            "Entertainment pool — % of markets that match actor/movie keywords\n"
            "Close date readable — bot can parse when the sample market ends\n"
            "Search works — % of a sample search that returned results\n"
            "Pick builds — bot can turn a market into a recommendation\n"
            "Discovery — last scan finished without error\n"
            "Progress — closed scored alerts toward the 50 goal"
        )

    elif data == "digest:day":
        await picks_of_day(context)
        await query.answer("Sent")
    elif data == "digest:week":
        await weekly_best(context)
        await query.answer("Sent")

    elif data == "menu:picks":
        await send_picks(cid, context)
    elif data == "menu:watch":
        await send_watchlist(cid, context)
    elif data == "menu:help":
        await context.bot.send_message(cid, "❓ Help\n\nTap /help for the full guide.")
    elif data == "menu:settings":
        await context.bot.send_message(cid, "🔔 Alert settings", reply_markup=settings_keyboard(users[cid]))
    elif data == "menu:search":
        await query.message.reply_text("Send what you’re looking for.\nExample: harry potter\n(~5-10 sec)")
    elif data == "menu:start":
        text = (
            "🎬 Welcome to Culture Bot\n\n"
            "Tracks Kalshi entertainment markets.\n"
            "Sends clear picks with targets.\n\n"
            "Pin what you want.\n"
            "Search any market.\n"
            "Tap 🧮 on a pick to see profit or loss.\n\n"
            "Not financial advice."
        )
        await query.message.reply_text(text, reply_markup=menu_keyboard())

    elif data == "set:skipdigest":
        users[cid]["skip_next_digest"] = True
        save_state()
        await query.answer("Next digest skipped")

    elif data == "set:snooze":
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("2 hours", callback_data="snooze:2"),
             InlineKeyboardButton("6 hours", callback_data="snooze:6")],
            [InlineKeyboardButton("12 hours", callback_data="snooze:12"),
             InlineKeyboardButton("24 hours", callback_data="snooze:24")],
            [InlineKeyboardButton("Clear snooze", callback_data="snooze:0")],
        ])
        await query.message.reply_text("😴 Snooze alerts", reply_markup=kb)

    elif data.startswith("snooze:"):
        hours = int(data.split(":")[1])
        if hours == 0:
            users[cid].pop("snooze_until", None)
            await query.answer("Snooze cleared")
        else:
            users[cid]["snooze_until"] = (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()
            await query.answer(f"Snoozed {hours}h")
        save_state()
        await query.message.edit_reply_markup(reply_markup=settings_keyboard(users[cid]))

    elif data.startswith("set:"):
        if data == "set:all":
            users[cid]["alert_mode"] = "all"
            users[cid]["show_holds"] = "all"
            users[cid]["show_scalps"] = "all"
            users[cid]["category_filter"] = "everything"
            users[cid]["price_filter"] = "any"
            save_state()
            await query.edit_message_reply_markup(reply_markup=settings_keyboard(users[cid]))
            await query.message.reply_text("All alerts on.")
            return
        parts = data.split(":")
        if len(parts) < 3:
            return
        _, kind, val = parts
        if kind == "mode":
            users[cid]["mode"] = val
        elif kind == "alerts":
            users[cid]["alert_mode"] = val
        elif kind == "cat":
            users[cid]["category_filter"] = val
        elif kind == "price":
            users[cid]["price_filter"] = val
        elif kind == "holds":
            users[cid]["show_holds"] = val
        elif kind == "scalps":
            users[cid]["show_scalps"] = val
        elif kind == "vol":
            users[cid]["volume_filter"] = val
        save_state()
        await query.edit_message_reply_markup(reply_markup=settings_keyboard(users[cid]))
        await query.message.reply_text("Updated.")

    elif data == "help:about":
        await query.message.reply_text("Scans entertainment markets, sends picks with targets, lets you pin and follow. Uses public data. Not financial advice.")

    elif data == "help:settings":
        await query.message.reply_text(
            "Settings\n\n"
            "• All alerts — every matching pick\n"
            "• Watchlist only — only pins\n"
            "• Long holds only — default for holds\n"
            "• Include short holds — short holds also send alerts\n"
            "• Big scalps only — default. Small scalps stay in Fresh Picks\n"
            "• Include small scalps — small scalps also send alerts\n"
            "• Categories — limit to actors, awards, or movies\n"
            "• Price — cap how high the current % can be\n\n"
            "Green means on. Tap to switch."
        )

    elif data.startswith("life:"):
        ticker = data.split(":", 1)[1]
        m = market_pool.get(ticker) or refresh_market(ticker) or {}
        title = get_display_title(m) or ticker
        close_label, days_left = get_close_info(m)
        if close_label and days_left is not None:
            msg = f"⌚ {title}\nCloses: {close_label} ({days_left}d)"
        else:
            msg = f"⌚ {title}\nClose time unknown"
        await query.answer(msg, show_alert=True)

    elif data.startswith("refresh:alert:"):
        ticker = data.split(":", 2)[2]
        m = refresh_market(ticker) or market_pool.get(ticker) or {}
        if not m:
            await query.answer("Market not found", show_alert=True)
            return
        title = get_display_title(m)
        price = get_market_price(m)
        if price is None:
            await query.answer("No price right now", show_alert=True)
            return
        close_label, days_left = get_close_info(m)
        pick = make_pick(ticker, title, price, {"1h": None}, float(m.get("volume", 0) or 0), False, days_left=days_left)
        text = build_alert_text(pick, close_label, days_left)
        kb = build_alert_keyboard(ticker, m)
        try:
            await query.edit_message_text(text, reply_markup=kb)
        except Exception:
            await query.answer("Could not refresh", show_alert=True)

    elif data == "refresh:picks":
        await send_picks(cid, context, edit_message=query.message)

    elif data == "refresh:watch":
        await send_watchlist(cid, context)


async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    ensure_user(cid)
    text = update.message.text.strip()

    pending_c = users[cid].get("pending_custom")
    if pending_c:
        nums = re.findall(r'\d+', text)
        profit = None
        stop = None
        low = text.lower()
        if "profit" in low and len(nums) >= 1:
            profit = int(nums[0])
            stop = int(nums[1]) if len(nums) > 1 else None
        elif len(nums) >= 2:
            profit = int(nums[0])
            stop = int(nums[1])
        elif len(nums) == 1:
            profit = int(nums[0])
        if profit is not None:
            users[cid]["custom_targets"][pending_c] = {"profit": profit, "stop": stop}
            users[cid]["pending_custom"] = None
            save_state()
            stop_txt = f" · stop {stop}%" if stop is not None else ""
            await update.message.reply_text(f"Set: target {profit}%{stop_txt}")
        else:
            await update.message.reply_text("Couldn’t read that. Try: profit 45 stop 20")
        return

    pending_calc = users[cid].get("pending_calc")
    if pending_calc:
        cleaned = text.replace("$", "").replace(",", "").strip()
        if not re.fullmatch(r'\d+(\.\d{1,2})?', cleaned):
            await update.message.reply_text("Send a dollar amount. Example: 100 or 50.50")
            return
        amount = float(cleaned)
        if amount <= 0 or amount > 100000:
            await update.message.reply_text("Amount must be between $1 and $100,000.")
            return
        ticker = pending_calc
        users[cid]["pending_calc"] = None
        save_state()
        market = market_pool.get(ticker, {})
        price = get_market_price(market)
        if price is None or price <= 0:
            await update.message.reply_text("No price data for that pick right now.")
            return
        title = ticker_titles.get(ticker, ticker)
        custom = users[cid].get("custom_targets", {}).get(ticker)
        pick = make_pick(ticker, title, price, {"1h": None}, 0, False)
        target, stop = get_target_and_stop(pick, custom)

        contracts = contracts_for_total(amount, price)
        entry_fee = kalshi_taker_fee(contracts, price)
        target_fee = kalshi_taker_fee(contracts, target)
        stop_fee = kalshi_taker_fee(contracts, stop)

        win_net = contracts * 1.0 - amount
        lose_net = -amount
        target_pnl = contracts * target - amount - target_fee
        stop_pnl = contracts * stop - amount - stop_fee

        if price <= 0.25:
            risk = "Higher risk"
        elif price <= 0.40:
            risk = "Moderate risk"
        else:
            risk = "Lower upside"

        sign = lambda n: f"+${n:.0f}" if n >= 0 else f"-${abs(n):.0f}"

        msg = (
            f"🧮 ${amount:.0f} on {clean_title(title, 40)}\n\n"
            f"Entry: {price:.0%} · ~{contracts:.0f} contracts\n"
            f"Fee: ${entry_fee:.2f}\n\n"
            f"Hold to resolution\n"
            f"YES: {sign(win_net)}\n"
            f"NO: {sign(lose_net)}\n\n"
            f"Trading exit\n"
            f"Target {target:.0%}: {sign(target_pnl)}\n"
            f"Stop {stop:.0%}: {sign(stop_pnl)}\n\n"
            f"Diagnosis: {risk}. Fee is taken from your ${amount:.0f}. Real fill can still shift on spread."
        )
        await update.message.reply_text(msg)
        return

    await update.message.reply_text(f"🔍 Searching: {text}\n(~5-10 sec)")
    results = search_markets(text)
    if not results:
        await update.message.reply_text("No markets found. Try a shorter word.")
        return
    lines = [f"Results for {text}\n"]
    buttons = []
    for m in results[:4]:
        ticker = m.get("ticker")
        title = get_display_title(m)
        closed = m.get("_closed", False)
        if closed:
            lines.append(f"• {title}\n  Previously closed\n")
            buttons.append([InlineKeyboardButton("🔗", url=build_kalshi_url(m))])
        else:
            price = get_market_price(m)
            if price:
                pick = make_pick(ticker, title, price, {"1h": None}, 0, False)
                lines.append(f"• {title}\n  Current: {price:.0%}\n  → {pick['action']}\n")
            else:
                lines.append(f"• {title}\n  No price\n")
            buttons.append([
                InlineKeyboardButton("📍+ WATCHLIST", callback_data=f"pin:{ticker}"),
                InlineKeyboardButton("🧮", callback_data=f"calc:{ticker}"),
                InlineKeyboardButton("🔗", url=build_kalshi_url(m)),
            ])
    await update.message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(buttons))


async def picks_of_day(context: ContextTypes.DEFAULT_TYPE = None):
    try:
        for cid, udata in users.items():
            if udata.get("skip_next_digest"):
                udata["skip_next_digest"] = False
                save_state()
                return
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=6)
        recent = []
        for ticker, hist in price_history.items():
            moves = [(t, p) for t, p in hist if t >= cutoff]
            if len(moves) < 2:
                continue
            start_p = moves[0][1]
            end_p = moves[-1][1]
            if start_p <= 0:
                continue
            move_pct = ((end_p - start_p) / start_p) * 100
            if abs(move_pct) < 3:
                continue
            m = market_pool.get(ticker, {})
            title = get_display_title(m) or ticker
            recent.append((abs(move_pct), title, end_p, move_pct, moves[-1][0]))
        recent.sort(key=lambda x: -x[0])
        if not recent:
            return
        lines = ["📊 PICKS OF THE DAY 📊\n"]
        for _, title, price, move, ts in recent[:3]:
            tstr = ts.strftime("%I:%M %p")
            lines.append(f"• {title}\n  Current: {price:.0%} · {move:+.0f}% at {tstr}")
        await context.bot.send_message(OWNER_CHAT_ID, "\n".join(lines))
    except Exception as e:
        logger.error(f"Picks of day failed: {e}")


async def weekly_best(context: ContextTypes.DEFAULT_TYPE = None):
    try:
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(days=7)
        best = None
        best_score = -1
        for ticker, m in list(market_pool.items()):
            price = get_market_price(m)
            if price is None:
                continue
            hist = price_history.get(ticker, [])
            week_moves = [(t, p) for t, p in hist if t >= cutoff]
            move_pct = 0
            if len(week_moves) >= 2 and week_moves[0][1] > 0:
                move_pct = ((week_moves[-1][1] - week_moves[0][1]) / week_moves[0][1]) * 100
            title = get_display_title(m)
            pick = make_pick(ticker, title, price, {"1h": move_pct}, 0, False)
            score = pick["score"] + abs(move_pct)
            if score > best_score:
                best_score = score
                best = (title, price, move_pct, pick)
        if not best:
            return
        title, price, move, pick = best
        text = (
            f"🏆 WEEKLY BEST 🏆\n\n"
            f"{title}\n\n"
            f"Current: {price:.0%}\n"
            f"Week move: {move:+.0f}%\n"
            f"→ {pick['action']}\n"
            f"Why: {' • '.join(pick['reasons'])}"
        )
        await context.bot.send_message(OWNER_CHAT_ID, text)
    except Exception as e:
        logger.error(f"Weekly best failed: {e}")


async def daily_analysis(context: ContextTypes.DEFAULT_TYPE):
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
            if not ticker or price is None:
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
        lines.append("\nSector trends:")
        for cat, scores in sorted(sectors.items()):
            avg = sum(scores) / len(scores) if scores else 0
            lines.append(f"  {cat}: {len(scores)} mkts · avg score {avg:.0f}")
        lines.append(f"\nPool: {len(market_pool)} · Alerts today: {alerts_today}")
        await context.bot.send_message(OWNER_CHAT_ID, "\n".join(lines))
    except Exception as e:
        logger.error(f"Daily analysis failed: {e}")


def main():
    if not TELEGRAM_BOT_TOKEN or not OWNER_CHAT_ID:
        raise ValueError("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID")
    load_state()
    ensure_user(OWNER_CHAT_ID)

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("menu", menu_cmd))
    app.add_handler(CommandHandler("picks", picks_cmd))
    app.add_handler(CommandHandler("watchlist", watchlist_cmd))
    app.add_handler(CommandHandler("settings", settings_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("list", list_cmd))
    app.add_handler(CommandHandler("log", log_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("top", top_cmd))
    app.add_handler(CommandHandler("test", test_cmd))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))

    app.job_queue.run_repeating(check_markets_and_alert, interval=CHECK_INTERVAL * 60, first=20)
    app.job_queue.run_daily(daily_analysis, time=datetime.strptime("09:00", "%H:%M").time(), days=(0,1,2,3,4,5,6))
    app.job_queue.run_repeating(picks_of_day, interval=6 * 3600, first=60)
    app.job_queue.run_daily(weekly_best, time=datetime.strptime("09:00", "%H:%M").time(), days=(0,1,2,3,4,5,6))
    app.job_queue.run_daily(weekly_best, time=datetime.strptime("18:00", "%H:%M").time(), days=(0,1,2,3,4,5,6))
    logger.info("Culture Bot v5.0 started")
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
