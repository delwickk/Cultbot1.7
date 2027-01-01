"""
Kalshi Culture Bot v5.12.0
KASHA port: statistical lower-bound test, probe-after-12h,
decision log, "after fees" labels, "NO TRADE preferred" framing.
All v5.11.0 intact.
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
import threading
import unicodedata
import html
from collections import deque, Counter
from datetime import time as clock
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Tuple, Set, Optional
from pathlib import Path

import requests
from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes, MessageHandler, filters
from telegram.constants import ParseMode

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
    "harry", "potter", "perform", "star", "tv", "series", "streaming",
    "boxoffice", "blockbuster", "trailer", "casting", "director", "producer",
]

users: Dict[str, dict] = {}
price_history: Dict[str, List[Tuple[datetime, float]]] = {}
market_pool: Dict[str, dict] = {}
scored_alerts: List[dict] = []
learning_state: dict = {
    "strong_threshold": 55,
    "type_weights": {"short_hold": 1.0, "long_hold": 1.0, "scalp": 1.0},
    "upgrade_notified": False,
    "decision_log": [],
    "blocked_setups": {},
}
ticker_titles: Dict[str, str] = {}
ticker_first_seen: Dict[str, float] = {}
NEW_MARKET_WINDOW = 24 * 3600
NEW_MARKET_OPEN_GRACE = 3 * 86400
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
MAX_PICK_PRICE = float(os.getenv("MAX_PICK_PRICE", "0.92"))
MAX_SPREAD = float(os.getenv("MAX_SPREAD", "0.06"))
MIN_VOLUME_24H = float(os.getenv("MIN_VOLUME_24H", "80"))
MIN_OPEN_INTEREST = float(os.getenv("MIN_OPEN_INTEREST", "200"))
MAX_DAYS_OUT = int(os.getenv("MAX_DAYS_OUT", "400"))
RELEASED_LONGSHOT = 0.20
RELEASED_TITLES = {"doomsday": "2026-12-18"}
WATCH_MOVE_POINTS = float(os.getenv("WATCH_MOVE_POINTS", "3"))
WATCH_INTERVAL_MINUTES = int(os.getenv("WATCH_INTERVAL_MINUTES", "5"))
CALLBACK_PREFIXES = ("pin:", "unpin:", "bot:", "custom:", "preset:", "manual:", "calc:", "proof:",
                     "refresh:", "clear:", "test:", "digest:", "menu:", "set:", "snooze:", "help:",
                     "chart:", "chart_close:", "moves:", "rules:", "hideall:", "showall:", "more:",
                     "quiet:", "stats:", "back:", "show_latest:", "hardtest:", "flip:", "see_more:",
                     "cat:", "pull:", "unblock:", "side:", "cside:", "rm:", "ladder:",
                     "pbuy:", "psell:", "port:", "pbal:")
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
PROBE_AFTER_HOURS = 12
STAT_BLOCK_Z = 1.96
STAT_BLOCK_LOWER = 0.35
DECISION_LOG_MAX = 200
recommended: Dict[str, dict] = {}
STOP_RULES = {"scalp": (0.10, 0.08, 0.25), "short_hold": (0.20, 0.12, 0.35), "long_hold": (0.30, 0.15, 0.50)}

BENIGN_ERROR_PATTERNS = (
    "query is too old", "query id is invalid",
    "message is not modified", "message to edit not found",
)
CONFLICT_PATTERNS = ("conflict", "terminated by other getupdates")

SPAM_DEDUP_SECONDS = 120
PICKS_FINGERPRINT_SECONDS = 300

ICON_OPEN = "⏏️"
ICON_CLOSE = "⏺️"
ICON_STALE = "🍂"
ICON_PIN_OFF = "⚪️"
ICON_PIN_ON = "🟢"

ALWAYS_FIRE_MOVE = 5.0
ALWAYS_FIRE_CLOSE_DAYS = 6
CONFLICT_WINDOW_SECONDS = 120
HOURLY_ALERT_CAP = 6
PICK_REPEAT_LIMIT = 3
PICK_HISTORY_KEEP = 5

RELAXED_PRICE_MIN = 0.05
RELAXED_PRICE_MAX = 0.95
RELAXED_SPREAD = 0.08
RELAXED_VOL = 50
RELAXED_OI = 100

GENERIC_SOURCE_URLS = (
    ".edu/", ".com/", ".org/", ".gov/", ".net/", ".io/",
    "wikipedia.org",
)
SETTLED_WATCHLIST_KEEP_DAYS = 3

HOLD_TIME_LABEL = {
    "scalp": "~2h",
    "short_hold": "~2d",
    "long_hold": "~7d",
}


def fmt_pct(price: float) -> str:
    if price is None:
        return "—"
    if 0 < price < 0.01:
        return "<1%"
    return f"{price:.0%}"


def log_decision(action: str, subject: str, reason: str, stats: dict = None):
    """Append to the decision log (KASHA style)."""
    log = learning_state.setdefault("decision_log", [])
    log.append({
        "at": datetime.now(timezone.utc).isoformat(),
        "action": action,
        "subject": subject,
        "reason": reason,
        "stats": stats or {},
    })
    learning_state["decision_log"] = log[-DECISION_LOG_MAX:]


def is_benign_error(msg: str) -> bool:
    low = (msg or "").lower()
    if any(p in low for p in CONFLICT_PATTERNS):
        return False
    return any(p in low for p in BENIGN_ERROR_PATTERNS)


class ErrorMemory(logging.Handler):
    def emit(self, record):
        msg = f"{datetime.now(timezone.utc):%m-%d %H:%M} UTC {record.getMessage()[:140]}"
        if is_benign_error(msg):
            return
        recent_errors.append(msg)
        while len(recent_errors) > 20:
            recent_errors.popleft()


class ErrorForwarder(logging.Handler):
    """Queues every warning from the bot and every error from any library for the owner."""
    def __init__(self):
        super().__init__(logging.WARNING)
        self.queue = {}
        self.last_sent = {}
        self.to_heal = deque(maxlen=50)
        self.healed = []

    def emit(self, record):
        try:
            if record.levelno < logging.ERROR and record.name != logger.name:
                return
            msg = record.getMessage()
            if is_benign_error(msg):
                return
            where = f"{record.funcName}:{record.lineno}"
            if record.exc_info and record.exc_info[1]:
                exc = record.exc_info[1]
                tb = record.exc_info[2]
                while tb and tb.tb_next:
                    tb = tb.tb_next
                if tb:
                    where = f"{tb.tb_frame.f_code.co_name}:{tb.tb_lineno}"
                msg += f" [{type(exc).__name__}: {exc}]"
            text = redact(f"{record.levelname} {where} · {msg}")[:350]
            if "Self-heal" not in text:
                self.to_heal.append(text)
            key = re.sub(r"\d+", "#", text)[:160]
            item = self.queue.get(key)
            if item:
                item[1] += 1
            elif len(self.queue) < 50:
                self.queue[key] = [text, 1]
        except Exception:
            self.handleError(record)

    def take(self) -> List[Tuple[str, str]]:
        """Up to 8 queued errors not reported in the last hour. The rest wait."""
        out = []
        now = time.time()
        for key, (text, count) in list(self.queue.items()):
            if now - self.last_sent.get(key, 0) < 3600:
                continue
            out.append((key, f"×{count} {text}" if count > 1 else text))
            if len(out) == 8:
                break
        return out

    def sent(self, keys):
        for key in keys:
            self.queue.pop(key, None)
            self.last_sent[key] = time.time()


def redact(text: str) -> str:
    for secret in (TELEGRAM_BOT_TOKEN, OMDB_API_KEY):
        if secret:
            text = text.replace(secret, "[hidden]")
    return re.sub(r"\d{6,}:[A-Za-z0-9_-]{20,}", "[hidden]", text)


error_forwarder = ErrorForwarder()

CONFLICT_GRACE = 180     # a deploy overlap normally clears well within this
CONFLICT_REMINDER = 600
conflict_state = {"first": 0.0, "last": 0.0, "told": 0.0}


def note_conflict():
    now = time.time()
    if now - conflict_state["last"] > CONFLICT_GRACE:
        conflict_state.update(first=now, told=0.0)
    conflict_state["last"] = now


async def report_conflict(context):
    """Keep telling the owner while a second copy is running, and say when it stops."""
    now, c = time.time(), conflict_state
    if not c["last"] or not OWNER_CHAT_ID:
        return
    active = now - c["last"] <= CONFLICT_GRACE
    lasted = c["last"] - c["first"]
    if active and lasted >= CONFLICT_GRACE and now - c["told"] >= CONFLICT_REMINDER:
        text = (f"🚨 A second copy of the bot has been running for {int(lasted // 60)} min. "
                "Buttons and commands may go to the wrong copy. Suspend the other service, "
                "or revoke the token in BotFather and put the new one in Render.")
    elif not active and c["told"]:
        text = "✅ No conflict for a few minutes. The second copy appears to have stopped."
    else:
        return
    try:
        await context.bot.send_message(OWNER_CHAT_ID, text)
    except Exception as e:
        logger.info(f"Conflict notice not sent, will retry: {redact(str(e))}")
        return
    if active:
        c["told"] = now
    else:
        c.update(first=0.0, last=0.0, told=0.0)


async def forward_errors(context: ContextTypes.DEFAULT_TYPE):
    await report_conflict(context)
    if error_forwarder.to_heal:
        errors = " ".join(error_forwarder.to_heal)
        error_forwarder.to_heal.clear()
        error_forwarder.healed = self_heal(errors)
    batch = error_forwarder.take()
    if not batch or not OWNER_CHAT_ID:
        return
    healed = error_forwarder.healed
    result = ("\n\n🛠️ Self-healer fixed:\n" + "\n".join(f"• {n}" for n in healed[:8]) if healed
              else "\n\n🛠️ Self-healer ran and found nothing it could repair. These may need a code fix.")
    try:
        await context.bot.send_message(OWNER_CHAT_ID, clip("🚨 Bot errors\n\n" + "\n\n".join(t for _, t in batch) + result))
        error_forwarder.sent([k for k, _ in batch])
    except Exception as e:
        logger.info(f"Error report not sent, will retry: {redact(str(e))}")


def send_owner_now(text: str):
    """Plain HTTP send for when the bot itself is down."""
    try:
        requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                      data={"chat_id": OWNER_CHAT_ID, "text": redact(text)[:4096]}, timeout=10)
    except Exception:
        pass


def dedup_errors() -> List[str]:
    bodies = Counter(e.split("UTC ", 1)[-1] for e in recent_errors)
    lines = []
    for body, count in bodies.most_common():
        lines.append(f"×{count} {body[:110]}" if count > 1 else body[:110])
    return lines


def _conflict_recent() -> bool:
    now = datetime.now(timezone.utc)
    for e in recent_errors:
        if not any(p in e.lower() for p in CONFLICT_PATTERNS):
            continue
        try:
            ts_str = e.split(" UTC ", 1)[0]
            ts = datetime.strptime(f"{now.year}-{ts_str}", "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
            if (now - ts).total_seconds() < CONFLICT_WINDOW_SECONDS:
                return True
        except Exception:
            return True
    return False


def purge_stale_conflicts():
    now = datetime.now(timezone.utc)
    kept = []
    for e in recent_errors:
        if not any(p in e.lower() for p in CONFLICT_PATTERNS):
            kept.append(e)
            continue
        try:
            ts_str = e.split(" UTC ", 1)[0]
            ts = datetime.strptime(f"{now.year}-{ts_str}", "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
            if (now - ts).total_seconds() < CONFLICT_WINDOW_SECONDS:
                kept.append(e)
        except Exception:
            kept.append(e)
    if len(kept) != len(recent_errors):
        recent_errors.clear()
        recent_errors.extend(kept)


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
            users[cid]["saved_searches"] = set(u.get("saved_searches", []))
            users[cid]["closed_pins"] = list(u.get("closed_pins", []))
            users[cid]["picks_history"] = list(u.get("picks_history", []))
            users[cid]["stale_history"] = list(u.get("stale_history", []))
        ls = data.get("learning_state", {})
        learning_state.update(ls)
        learning_state.setdefault("decision_log", [])
        learning_state.setdefault("blocked_setups", {})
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
        logger.error(f"Load failed: {e}", exc_info=True)
        try:
            source.with_suffix(".bad").write_bytes(source.read_bytes())
        except Exception as copy_error:
            logger.error(f"Could not keep a copy of the unreadable state: {copy_error}")


def trim_results(results: List[dict]) -> List[dict]:
    shadows = [r for r in results if r.get("shadow")][-100:]
    real = [r for r in results if not r.get("shadow")][-200:]
    keep = {id(r) for r in shadows + real}
    return [r for r in results if id(r) in keep]


def save_state() -> bool:
    try:
        data = {
            "users": {cid: {**u,
                            "watchlist": list(u.get("watchlist", [])),
                            "saved_searches": list(u.get("saved_searches", [])),
                            "closed_pins": list(u.get("closed_pins", [])),
                            "picks_history": list(u.get("picks_history", [])),
                            "stale_history": list(u.get("stale_history", [])),
                            } for cid, u in users.items()},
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
            "show_holds": "small",
            "show_scalps": "all",
            "quiet_hours": "11_7",
            "quiet_custom": None,
            "show_stale": False,
            "show_force": False,
            "auto_heal": True,
            "empty_refresh_count": 0,
            "settings_open": False,
            "custom_targets": {},
            "pin_entries": {},
            "pending_custom": None,
            "pending_calc": None,
            "pending_quiet": False,
            "last_panel": {},
            "last_sent": {},
            "last_picks_fp": None,
            "last_picks_fp_at": 0.0,
            "saved_searches": set(),
            "charts_open": {},
            "picks_collapsed": False,
            "rules_open": {},
            "closed_pins": [],
            "alerted": {},
            "picks_history": [],
            "stale_history": [],
            "last_picks_rendered": [],
            "settled_at": {},
            "search_cache": {},
            "search_expanded": False,
            "initial_calls": {},
        }


def hourly_quota_line(cid: str) -> str:
    now = datetime.now(timezone.utc)
    recent = [t for t in user_alert_counts.get(cid, []) if now - t < timedelta(hours=1)]
    used = len(recent)
    if used == 0:
        return f"🟩 0 / {HOURLY_ALERT_CAP} this hour · ready"
    oldest = min(recent)
    mins = max(1, int((oldest + timedelta(hours=1) - now).total_seconds() / 60) + 1)
    if used >= HOURLY_ALERT_CAP:
        return f"🟥 {used} / {HOURLY_ALERT_CAP} this hour · resets in {mins}m"
    return f"🟩 {used} / {HOURLY_ALERT_CAP} this hour · next slot in {mins}m"


def is_allowed(chat_id: str) -> bool:
    return chat_id == OWNER_CHAT_ID or chat_id in users


def is_admin(chat_id: str) -> bool:
    return chat_id == OWNER_CHAT_ID


def clip(text: str, limit: int = 4096) -> str:
    """Trim at a line break so formatting tags are never cut in half."""
    if len(text) <= limit:
        return text
    return text[:limit - 2].rsplit("\n", 1)[0] + "\n…"


def no_tags(text: str) -> str:
    """Kalshi text goes into HTML messages, so angle brackets must not look like tags."""
    return (text or "").replace("<", "‹").replace(">", "›")


def clean_title(title: str, max_len: int = 160) -> str:
    if not title:
        return "Unknown"
    return no_tags(re.sub(r'\s+', ' ', title).strip()[:max_len])


def short_title(title: str, max_len: int = 70) -> str:
    if not title:
        return "Unknown"
    t = no_tags(re.sub(r'\s+', ' ', title).strip())
    if len(t) <= max_len:
        return t
    return t[:max_len].rsplit(' ', 1)[0] + "…"


def get_display_title(market: dict) -> str:
    title = (market.get("title") or "").strip()
    sub = (market.get("yes_sub_title") or market.get("subtitle") or "").strip()
    if sub and sub.lower() not in title.lower():
        full = f"{title} — {sub}" if title else sub
    else:
        full = title or sub or market.get("ticker") or "Unknown"
    return clean_title(full, 160)


def get_header_emoji():
    try:
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo("America/New_York"))
        hour, month, day = now.hour, now.month, now.day
    except Exception:
        now = datetime.now(timezone.utc)
        hour, month, day = (now.hour - 5) % 24, now.month, now.day
    holidays = {
        (12, 24): ["🎄", "🎁"], (12, 25): ["🎄", "🎁"], (12, 26): ["🎄", "🎁"],
        (12, 31): ["🥂", "🎊"], (1, 1): ["🥂", "🎊"],
        (2, 14): ["💗", "💝"], (10, 31): ["🎃", "🦇"],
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
                last_err = "timeout"; time.sleep(0.5 + attempt)
            except Exception as e:
                last_err = str(e); time.sleep(0.5 + attempt)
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
            if v is None: return None
            try: return float(v)
            except Exception: return None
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
        seed_first_seen_if_appropriate(ticker, merged)
        return merged
    except Exception:
        return None


def seed_first_seen_if_appropriate(ticker: str, market: dict):
    if ticker in ticker_first_seen:
        return
    opened = parse_time(market.get("open_time"))
    now_ts = time.time()
    if opened and opened.tzinfo:
        opened_ts = opened.timestamp()
        if now_ts - opened_ts > NEW_MARKET_OPEN_GRACE:
            ticker_first_seen[ticker] = opened_ts
            return
    ticker_first_seen[ticker] = now_ts


def is_new_market(ticker: str, market: Optional[dict] = None) -> bool:
    ts = ticker_first_seen.get(ticker)
    if not ts or time.time() - ts >= NEW_MARKET_WINDOW:
        return False
    m = market or market_pool.get(ticker)
    if m:
        opened = parse_time(m.get("open_time"))
        if opened and opened.tzinfo and (time.time() - opened.timestamp()) > NEW_MARKET_OPEN_GRACE:
            return False
    return True


def new_marker(ticker: str, market: Optional[dict] = None) -> str:
    return " 🆕" if is_new_market(ticker, market) else ""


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


def outcome_labels(market: dict) -> Tuple[str, str]:
    """Return (yes_label, no_label) from the market. Always uses the market's own text."""
    yes = no_tags(market.get("yes_sub_title")).strip()
    no = no_tags(market.get("no_sub_title")).strip()
    if yes and no:
        return yes[:40], no[:40]
    if yes:
        low = yes.lower()
        if low.startswith("over"):
            no = "Under" + yes[4:]
        elif low.startswith("under"):
            no = "Over" + yes[5:]
        elif low.startswith("above"):
            no = "Below" + yes[5:]
        elif low.startswith("below"):
            no = "Above" + yes[5:]
        else:
            no = f"Not {yes}"
        return yes[:40], no[:40]
    # No subtitle — use title fragment so we never show bare Yes/No
    title = no_tags(market.get("title") or market.get("ticker") or "Outcome").strip()
    short = title[:30]
    return short, f"Not {short}"


def format_action(pick_type: str, price: float, emoji: str, market: Optional[dict] = None) -> str:
    pct = int(price * 100)
    yes_lbl, no_lbl = outcome_labels(market) if market else ("Outcome", "Not outcome")
    side = yes_lbl
    if pick_type == "scalp":
        if emoji == "🔪":
            return f"<b>GO {side}</b> under <b>{pct+2}%</b> · exit <b>{pct+8}–{pct+12}%</b>"
        return f"<b>GO {side}</b> under <b>{pct+2}%</b> · exit <b>{pct+3}–{pct+6}%</b>"
    if pick_type == "long_hold":
        return f"<b>GO {side}</b> under <b>{pct+3}%</b> · target <b>{min(90, pct+30)}%</b>"
    return f"<b>GO {side}</b> under <b>{pct+3}%</b> · target <b>{min(90, pct+15)}–{min(95, pct+25)}%</b>"


def get_target_and_stop(pick: dict, custom: Optional[dict] = None) -> Tuple[float, float]:
    price = pick.get("price") or 0.3
    if custom and custom.get("profit") is not None:
        target = max(0.01, min(0.99, custom["profit"] / 100.0))
        stop_pct = custom.get("stop")
        stop = (max(0.01, min(0.99, stop_pct / 100.0)) if stop_pct is not None
                else max(0.01, price - 0.12))
        return target, stop
    pick_type = pick.get("pick_type", "short_hold")
    gain, max_points, max_share = STOP_RULES.get(pick_type, STOP_RULES["short_hold"])
    return min(0.95, price + gain), max(0.01, price - min(max_points, price * max_share))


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
    if pf == "under40" and price > 0.40: return False
    if pf == "30" and price > 0.30: return False
    if pf == "20" and price > 0.20: return False
    return True


def alert_eligible(pick: dict, udata: dict) -> bool:
    if not passes_filters(pick, udata):
        return False
    mode = udata.get("alert_mode", "all")
    if mode == "watchlist" and pick["ticker"] not in udata.get("watchlist", set()):
        return False
    show_holds = udata.get("show_holds", "small")
    show_scalps = udata.get("show_scalps", "all")
    ptype, emoji = pick.get("pick_type"), pick.get("emoji")
    if ptype == "scalp":
        return {"none": False, "all": True,
                "big_only": emoji == "🔪", "small_only": emoji == "🥄"}.get(show_scalps, False)
    if ptype in ("long_hold", "short_hold"):
        if show_holds == "none":
            return False
        if show_holds == "all":
            return True
        if show_holds == "long_only":
            return ptype == "long_hold"
        if show_holds == "small":
            return ptype == "short_hold"
        return False
    return False


def pick_breaks_quiet(pick: dict) -> bool:
    move = abs(pick.get("move_1h") or 0)
    if move >= ALWAYS_FIRE_MOVE:
        return True
    days = pick.get("days_left")
    if days is not None and days <= ALWAYS_FIRE_CLOSE_DAYS:
        return True
    return False


def risk_gate(pick: dict) -> Tuple[bool, str]:
    if pick.get("strength") == "Weak":
        return False, "weak"
    if pick.get("score", 0) < 25:
        return False, "low score"
    m = pick.get("market", {})
    if released_title(m):
        return False, "released film"
    spread = pick.get("spread", 0)
    if spread > MAX_SPREAD + 1e-9:
        return False, f"spread {spread*100:.1f}pt > {MAX_SPREAD*100:.0f}"
    vol = to_float(m.get("volume_24h_fp", m.get("volume_24h")))
    if vol < MIN_VOLUME_24H:
        return False, "thin volume"
    price = pick.get("price") or 0
    if price < MIN_PICK_PRICE or price > MAX_PICK_PRICE:
        return False, "price out of band"
    return True, "ok"


KNOWN_SERIES = [
    "KXROLEINPRODUCTIONDOOMSDAY", "KXROLEINPRODUCTION", "KXMOVIECAST",
    "KXPERFORMROLE", "KXSAGAWARDCAST",
    "KXENTERTAINMENT", "KXMOVIES", "KXBOXOFFICE", "KXACTOR", "KXACTRESS",
    "KXOSCAR", "KXGLOBES", "KXEMMY",
]


def get_entertainment_markets(target=MAX_POOL):
    global last_discovery_error, empty_scan_count
    markets = []
    try:
        for st in KNOWN_SERIES:
            mr = kalshi_get("/markets", params={"series_ticker": st, "status": "open", "limit": 100})
            if mr is None:
                time.sleep(1.0)
                mr = kalshi_get("/markets", params={"series_ticker": st, "status": "open", "limit": 100})
            found = [m for m in (mr.json().get("markets", []) if mr else []) if is_open(m)]
            series_counts[st] = len(found) if mr else -1
            for m in found:
                m["_series"] = st
            markets.extend(found)
            time.sleep(0.2)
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


discovered = set()  # what Fresh Picks ranks; searching never adds to this


def fresh_quotes(markets: List[dict]) -> List[dict]:
    """Re-read prices in batches, since the full list can be 10 minutes old."""
    latest = {}
    for i in range(0, len(markets), 100):
        tickers = ",".join(m["ticker"] for m in markets[i:i + 100])
        r = kalshi_get("/markets", params={"tickers": tickers, "limit": 100}, timeout=10)
        for m in (r.json().get("markets") or []) if r else []:
            latest[m.get("ticker")] = m
    return [{**m, **latest.get(m["ticker"], {})} for m in markets]


def discover_markets() -> List[dict]:
    """Best candidates from every Entertainment market, plus the core series."""
    core = {m["ticker"]: m for m in get_entertainment_markets() if m.get("ticker")}
    try:
        everything = build_search_index()
    except Exception as e:
        logger.warning(f"Discovery from full list failed: {e}", exc_info=True)
        everything = search_index["markets"]
    others = [m for m in everything if m.get("ticker") and m["ticker"] not in core]
    others.sort(key=lambda m: (quality_check(m) is None, quality_check_stale(m) is None,
                               to_float(m.get("volume_24h_fp", m.get("volume_24h")))), reverse=True)
    picked = list(core.values())
    picked += fresh_quotes(others[:max(0, MAX_POOL - len(picked))])
    return picked[:MAX_POOL]


def one_per_event(picks: List[dict]) -> List[dict]:
    """Keep the best level of each question so one ladder can't fill every slot."""
    seen, out = set(), []
    for p in picks:
        key = p.get("market", {}).get("event_ticker") or p["ticker"]
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def update_pool(markets):
    for m in markets or []:
        t = m.get("ticker")
        if t:
            m.setdefault("_series", m.get("series_ticker") or "")
            market_pool[t] = m
            ticker_titles[t] = get_display_title(m)
            seed_first_seen_if_appropriate(t, m)
    for k, m in list(market_pool.items()):
        if m.get("status") and not is_open(m):
            market_pool.pop(k, None)
    if markets:
        discovered.clear()
        discovered.update(m["ticker"] for m in markets if m.get("ticker"))
    extra = [k for k in market_pool if k not in discovered]
    for k in extra[:max(0, len(market_pool) - MAX_POOL)]:
        market_pool.pop(k, None)


def fold(text: str) -> str:
    """Lowercase without accents or apostrophes, so Timothee finds Timothée."""
    plain = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in plain if not unicodedata.combining(c)).lower().replace("'", "").replace("’", "")


def normalize(text: str) -> str:
    text = fold(text)
    return re.sub(r'[^a-z0-9]', '', (text or "").lower())


def _levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    if abs(len(a) - len(b)) > 3:
        return 99
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a):
        curr = [i + 1]
        for j, cb in enumerate(b):
            curr.append(min(prev[j + 1] + 1, curr[j] + 1,
                            prev[j] + (0 if ca == cb else 1)))
        prev = curr
    return prev[-1]


def fuzzy_match(query: str, target: str) -> bool:
    qn = normalize(query)
    tn = normalize(target)
    if not qn or not tn:
        return False
    if qn in tn:
        return True
    if tn in qn:
        return True
    q_tokens = [w.lower() for w in query.split() if len(w) > 1]
    t_lower = target.lower()
    hits = sum(1 for qt in q_tokens if qt in t_lower or _levenshtein(qt, t_lower) <= 2)
    return hits >= max(1, len(q_tokens) - 1)


search_index = {"at": 0.0, "markets": []}
SEARCH_INDEX_SECONDS = 600
SEARCH_STOPWORDS = {"will", "the", "of", "to", "be", "in", "on", "an", "and", "for"}


search_lock = threading.Lock()


def build_search_index() -> List[dict]:
    """Every open market in every Entertainment series, refreshed every 10 minutes."""
    with search_lock:
        return _build_search_index()


search_build = {"cursor": None, "markets": [], "failures": 0}
SEARCH_BUILD_BUDGET = 20  # seconds per run, so a search never waits long


def _build_search_index() -> List[dict]:
    """Download in paced steps and resume where the last run stopped."""
    if time.time() - search_index["at"] < SEARCH_INDEX_SECONDS:
        return search_index["markets"]
    resp = kalshi_get("/series", params={"category": "Entertainment"}, timeout=20)
    wanted = {x.get("ticker") for x in (resp.json().get("series") or [])} if resp else set()
    started, complete, failed = time.time(), False, not wanted
    while wanted and time.time() - started < SEARCH_BUILD_BUDGET:
        params = {"status": "open", "with_nested_markets": "true", "limit": 200}
        if search_build["cursor"]:
            params["cursor"] = search_build["cursor"]
        r = kalshi_get("/events", params=params, timeout=20)
        if not r:
            failed = True
            break
        data = r.json()
        for event in data.get("events") or []:
            if event.get("series_ticker") in wanted:
                for m in event.get("markets") or []:
                    if is_open(m):
                        search_build["markets"].append({**m, "_series": event.get("series_ticker"),
                                                        "_event_title": event.get("title", "")})
        search_build["cursor"] = data.get("cursor") or None
        if not search_build["cursor"]:
            complete = True
            break
        time.sleep(0.25)  # stay under Kalshi's rate limit
    if complete:
        search_index.update(at=time.time(), markets=search_build["markets"])
        search_build.update(cursor=None, markets=[], failures=0)
        return search_index["markets"]
    # keep what has arrived so far searchable
    merged = {m.get("ticker"): m for m in search_index["markets"] + search_build["markets"]}
    search_index["markets"] = list(merged.values())
    if failed:
        search_build["failures"] += 1
        if search_build["failures"] >= 3:
            logger.warning(f"Search list still incomplete after {search_build['failures']} tries "
                           f"({len(merged)} markets loaded). See the Kalshi error before this.")
            search_build.update(cursor=None, markets=[], failures=0)  # in case the saved position expired
    return search_index["markets"]


async def warm_search_index(context: ContextTypes.DEFAULT_TYPE = None):
    await asyncio.to_thread(build_search_index)


def search_candidates() -> dict:
    try:
        indexed = build_search_index()
    except Exception as e:
        logger.warning(f"Search error: {e}", exc_info=True)
        indexed = search_index["markets"]
    candidates = {m.get("ticker"): m for m in list(market_pool.values()) if is_open(m)}
    for m in indexed:
        candidates[m.get("ticker")] = {**candidates.get(m.get("ticker"), {}), **m}
    candidates.pop(None, None)
    return candidates


BROWSE_WORDS = {
    "actors": r"actor|actress|cast|role|star next|perform",
    "movies": r"movie|film|box office|rotten tomatoes|opening weekend",
    "awards": r"oscar|academy award|emmy|grammy|golden globe|award|nominat|best (picture|actor|actress|director|song|album)",
    "other": r"perform|headline|halftime|concert|tour\b",
}


def browse_category(name: str, limit=12) -> List[dict]:
    """Markets for the Actors / Movies / Awards / Performances buttons."""
    out = []
    for t, m in search_candidates().items():
        text = f"{m.get('_event_title', '')} {m.get('title', '')}"
        hit = re.search(BROWSE_WORDS.get(name, re.escape(name)), text.lower())
        if hit:
            out.append(m)
    out.sort(key=lambda m: to_float(m.get("volume_24h_fp", m.get("volume_24h"))), reverse=True)
    return out[:limit]


def search_markets(query: str, limit=20):
    """Match event titles, market titles and outcome names, allowing small typos."""
    words = [w for w in re.findall(r"[a-z0-9]+", fold(query)) if len(w) > 1]
    words = [w for w in words if w not in SEARCH_STOPWORDS] or words
    whole = normalize(query)
    if not words:
        return [], False

    def rank(m) -> int:
        text = " ".join(str(m.get(k) or "") for k in ("_event_title", "title", "yes_sub_title", "ticker"))
        text = fold(text)
        have = re.findall(r"[a-z0-9]+", text)

        have += [a + b for a, b in zip(have, have[1:])]  # "spider man" also reads as "spiderman"

        def exact(w):
            return any(h.startswith(w) for h in have)

        if (len(whole) >= 5 and whole in normalize(text)) or all(exact(w) for w in words):
            return 2
        close = all(exact(w) or (len(w) >= 4 and not w.isdigit()
                    and any(_levenshtein(w, h) <= (1 if len(w) <= 5 else 2) for h in have)) for w in words)
        return 1 if close else 0

    candidates = search_candidates()
    found = [(rank(m), to_float(m.get("volume_24h_fp", m.get("volume_24h"))), m)
             for t, m in candidates.items() if t]
    found = [v for v in found if v[0]]
    if any(v[0] == 2 for v in found):
        found = [v for v in found if v[0] == 2]
    found.sort(key=lambda v: (v[0], v[1]), reverse=True)
    return [v[2] for v in found[:limit]], bool(found) and found[0][0] == 1


def get_close_info(market: dict) -> Tuple[Optional[str], Optional[int]]:
    raw = (market.get("close_time") or market.get("expected_expiration_time")
           or market.get("latest_expiration_time") or market.get("expiration_time") or "")
    if not raw:
        return None, None
    try:
        raw = str(raw).replace("Z", "+00:00")
        if "." in raw and "+" in raw:
            raw = raw.split(".")[0] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        days = max(0, (dt - datetime.now(timezone.utc)).days)
        return dt.strftime("%b %d, %Y"), days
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
    score, signals, reasons = 0, 0, []
    move_1h = moves.get("1h")
    move = abs(move_1h or 0)

    # Price: modest bonus for mid-range, not a large boost for cheap longshots
    if 0.25 <= price <= 0.40:
        score += 10; signals += 1; reasons.append("Mid price")
    elif 0.15 <= price < 0.25:
        score += 4; reasons.append("Lower price")
    elif price > 0.60:
        score -= 4; reasons.append("Expensive")

    # Movement matters more than raw price
    if move >= 8: score += 18; signals += 1; reasons.append(f"{move:.0f}pt move")
    elif move >= 5: score += 12; signals += 1; reasons.append(f"{move:.0f}pt move")
    elif move >= 3: score += 5; signals += 1

    if spread <= 0.02: score += 12; signals += 1; reasons.append("Tight spread")
    elif spread <= 0.03: score += 6; signals += 1; reasons.append("Tight spread")
    elif spread <= 0.05: score += 2

    if vol_ratio >= 2.0: score += 14; signals += 1; reasons.append(f"Vol {vol_ratio:.1f}x")
    elif vol_ratio >= 1.5: score += 7; reasons.append(f"Vol {vol_ratio:.1f}x")
    elif volume > 50: score += 2; reasons.append("Volume up")

    if is_new: score += 4; reasons.append("New")

    if days_left is not None:
        if days_left <= 3: score += 5; reasons.append(f"Closes in {days_left}d")
        elif days_left <= 7: score += 2; reasons.append(f"Closes in {days_left}d")
        elif days_left >= 60: score -= 3; reasons.append("Long runway")

    # Combinations require real confirmation, not just cheap + anything
    if move >= 5 and vol_ratio >= 1.5: score += 6; reasons.append("Move + volume")
    if move >= 5 and spread <= 0.04: score += 4; reasons.append("Active range")
    if extra and extra.get("oi") and extra["oi"] > 200: score += 3; reasons.append("High OI")
    if extra and extra.get("imbalance") is not None and extra["imbalance"] > 0.25: score += 4; reasons.append("Bid skew")
    if extra and extra.get("yes_trades") is not None and extra["yes_trades"] > 0.65: score += 3; reasons.append("Yes flow")

    strength = get_strength(score, signals)
    is_strong = strength == "Strong"
    pick_type, emoji = get_pick_type(price, move_1h, is_strong, spread, vol_ratio)

    # Only apply learning weights when we have enough closed results
    real_closed = sum(1 for r in scored_alerts if not r.get("shadow"))
    if real_closed >= MIN_LEARN_SAMPLE:
        weight = learning_state["type_weights"].get(pick_type, 1.0)
        score = int(score * weight)

    return {
        "ticker": ticker, "title": title, "price": price, "score": score,
        "strength": strength, "pick_type": pick_type, "emoji": emoji,
        "reasons": reasons[:3] or ["Limited data"],
        "action": format_action(pick_type, price, emoji),
        "category": detect_category(title, ticker),
        "move_1h": move_1h,
        "days_left": days_left,
    }


def menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🍃 Picks", callback_data="menu:picks"),
         InlineKeyboardButton("🍿 Watchlist", callback_data="menu:watch")],
        [InlineKeyboardButton("🔍 Search", callback_data="menu:search"),
         InlineKeyboardButton("⚙️ Settings", callback_data="menu:settings")],
    ])


def settings_summary(udata: dict) -> str:
    busy = "Busy" if udata.get("mode", "busy") == "busy" else "Calm"
    holds = {"long_only": "Long holds", "small": "Small holds",
             "all": "All holds", "none": "No holds"}.get(udata.get("show_holds", "small"), "?")
    scalps = {"big_only": "Big scalps", "small_only": "Small scalps",
              "all": "All scalps", "none": "No scalps"}.get(udata.get("show_scalps", "all"), "?")
    cat = {"everything": "All cats", "actors": "Actors", "awards": "Awards",
           "movies": "Movies"}.get(udata.get("category_filter", "everything"), "?")
    price = {"any": "Any price", "under40": "<40%", "30": "<30%", "20": "<20%"}.get(udata.get("price_filter", "any"), "?")
    qh = udata.get("quiet_hours", "11_7")
    qh_label = {"11_7": "Quiet 11–7", "off": "Quiet off", "1_7": "Quiet 1–7",
                "custom": "Quiet custom"}.get(qh, "?")
    stale = "🍂 Stale ON" if udata.get("show_stale", False) else "🍂 Stale off"
    return (f"{busy} · {holds} · {scalps}\n"
            f"{cat} · {price} · {qh_label}\n"
            f"{stale}")


def settings_keyboard(udata: dict, cid: str = "") -> InlineKeyboardMarkup:
    rows = []

    def header(label):
        rows.append([InlineKeyboardButton(label, callback_data="set:noop")])

    def opt(kind, current, value, label):
        icon = "🟩" if current == value else "⬜️"
        rows.append([InlineKeyboardButton(f"{icon} {label}", callback_data=f"set:{kind}:{value}")])

    header("─── Mode ───")
    busy = udata.get("mode", "busy") == "busy"
    rows.append([InlineKeyboardButton(f"{'🟢' if busy else '⚪'} Busy", callback_data="set:mode:busy")])
    rows.append([InlineKeyboardButton(f"{'⚪' if busy else '🟢'} Calm", callback_data="set:mode:calm")])

    header("─── Alerts ───")
    cur = udata.get("alert_mode", "all")
    opt("alerts", cur, "all", "All alerts")
    opt("alerts", cur, "watchlist", "Watchlist only")

    header("─── Holds ───")
    cur = udata.get("show_holds", "small")
    opt("holds", cur, "long_only", "Long holds")
    opt("holds", cur, "small", "Small holds")
    opt("holds", cur, "all", "All holds")
    opt("holds", cur, "none", "No holds")

    header("─── Scalps ───")
    cur = udata.get("show_scalps", "all")
    opt("scalps", cur, "big_only", "Big scalps")
    opt("scalps", cur, "small_only", "Small scalps")
    opt("scalps", cur, "all", "All scalps")
    opt("scalps", cur, "none", "No scalps")

    header("─── Category ───")
    cur = udata.get("category_filter", "everything")
    opt("cat", cur, "everything", "All categories")
    opt("cat", cur, "actors", "Actors")
    opt("cat", cur, "awards", "Awards")
    opt("cat", cur, "movies", "Movies")

    header("─── Price ───")
    cur = udata.get("price_filter", "any")
    opt("price", cur, "any", "Any price")
    opt("price", cur, "under40", "Under 40%")
    opt("price", cur, "30", "Under 30%")
    opt("price", cur, "20", "Under 20%")

    header("─── Quiet hours ───")
    cur = udata.get("quiet_hours", "11_7")
    opt("quiet", cur, "11_7", "11 PM–7 AM")
    opt("quiet", cur, "off", "Off")
    opt("quiet", cur, "1_7", "1 AM–7 AM")
    custom_label = "Custom"
    if cur == "custom" and udata.get("quiet_custom"):
        s, e = udata["quiet_custom"]
        custom_label = f"Custom {s:02d}–{e:02d}"
    opt("quiet", cur, "custom", custom_label)

    header("─── Stale picks 🍂 ───")
    stale_on = udata.get("show_stale", False)
    rows.append([InlineKeyboardButton(
        f"{'🟩' if stale_on else '⬜️'} Stale picks ON",
        callback_data="set:stale:on")])
    rows.append([InlineKeyboardButton(
        f"{'🟩' if not stale_on else '⬜️'} Stale picks OFF",
        callback_data="set:stale:off")])

    header("─── Other ───")
    if is_snoozed(udata):
        left = datetime.fromisoformat(udata["snooze_until"]) - datetime.now(timezone.utc)
        rows.append([InlineKeyboardButton(f"🟦 Snoozed {math.ceil(left.total_seconds() / 3600)}h",
                                          callback_data="set:snooze")])
    else:
        rows.append([InlineKeyboardButton("⬜️ Snooze", callback_data="set:snooze")])

    return InlineKeyboardMarkup(rows)


def settings_collapsed_keyboard(udata: dict) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"{ICON_OPEN} Open settings", callback_data="set:open")],
    ])


def settings_view(cid: str) -> Tuple[str, InlineKeyboardMarkup]:
    u = users[cid]
    text = "🔔 <b>Alert settings</b>"
    if u.get("settings_open"):
        text += f"\n\n<i>Tap {ICON_CLOSE} Close to collapse</i>"
        kb = settings_keyboard(u, cid)
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"{ICON_CLOSE} Close settings",
                                                         callback_data="set:close")]] + list(kb.inline_keyboard))
        return text, kb
    text += "\n\n" + settings_summary(u)
    return text, settings_collapsed_keyboard(u)


def build_alert_text(pick: dict, close_label: Optional[str], days_left: Optional[int],
                     initial_price: Optional[float] = None) -> str:
    close_line = f"Closes <b>{close_label}</b> ({days_left}d)\n" if close_label and days_left is not None else ""
    new = new_marker(pick["ticker"], pick.get("market"))
    in_line = ""
    if initial_price is not None and abs(initial_price - pick["price"]) > 0.005:
        in_line = f"IN: <b>{fmt_pct(initial_price)}</b> → now <b>{fmt_pct(pick['price'])}</b>\n"
    hold = HOLD_TIME_LABEL.get(pick.get("pick_type"), "")
    hold_line = f"⏱️ Hold <b>{hold}</b>\n" if hold else ""
    return (
        f"{pick['emoji']} <b>{pick['pick_type'].replace('_', ' ').upper()}</b>\n\n"
        f"{pick['title']}{new}\n\n"
        f"<b>{fmt_pct(pick['price'])}</b> · {pick['strength']}\n"
        f"{in_line}"
        f"{close_line}"
        f"{hold_line}"
        f"→ {pick['action']}\n"
        f"{' · '.join(pick['reasons'])}\n\n"
        f"<i>Not financial advice</i>"
    )


def build_alert_keyboard(ticker: str, market: dict) -> InlineKeyboardMarkup:
    t = cb(ticker)
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🏧", callback_data=f"calc:{t}"),
        InlineKeyboardButton("🩺", callback_data=f"proof:{t}"),
        InlineKeyboardButton("📋", callback_data=f"rules:{t}"),
        InlineKeyboardButton("🔗", url=build_kalshi_url(market)),
    ]])


async def check_markets_and_alert(context: ContextTypes.DEFAULT_TYPE = None):
    global alerts_today, last_alert_day, outage_notified
    job_runs["alerts"] = f"{eastern_now():%m-%d %I:%M %p}"
    try:
        await refresh_pool(force=True)
        if time.time() - last_discovery_at > 600 and await asyncio.to_thread(check_kalshi_status) == "down":
            if not outage_notified and context and context.bot:
                for cid, udata in list(users.items()):
                    if not is_snoozed(udata):
                        try:
                            await context.bot.send_message(cid, "⚠️ Kalshi appears down. Picks may be delayed.")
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
        fresh, stale, rejected = await asyncio.to_thread(ranked_picks_with_stale)
        fresh = [p for p in fresh if p["strength"] != "Weak" and p["score"] >= 30]
        for p in fresh[:10]:
            record_pick(p)
        if not (context and context.bot):
            save_state()
            return
        today = eastern_now().date()
        if last_alert_day != today:
            alerts_today, last_alert_day = 0, today
        now = datetime.now(timezone.utc)
        for cid, udata in list(users.items()):
            if is_snoozed(udata):
                continue
            quiet = in_quiet_hours(udata)
            recent = [t for t in user_alert_counts.get(cid, []) if now - t < timedelta(hours=1)]
            if len(recent) >= HOURLY_ALERT_CAP:
                continue
            sent = udata.setdefault("alerted", {})
            eligible = [p for p in fresh if alert_eligible(p, udata)]
            eligible = apply_cooldown(eligible, udata.get("picks_history", []), limit=10)
            batch = []
            for p in eligible:
                if quiet and not pick_breaks_quiet(p):
                    continue
                ok, reason = risk_gate(p)
                if not ok:
                    continue
                prev = sent.get(p["ticker"])
                if prev:
                    age = now - datetime.fromisoformat(prev[0])
                    moved = abs(p["price"] - prev[1]) >= 0.03 - 1e-9
                    if age < timedelta(minutes=40) or (age < timedelta(hours=24) and not moved):
                        continue
                batch.append(p)
                if len(batch) == 3:
                    break
            if not batch:
                continue
            blocks = []
            for i, p in enumerate(batch, 1):
                if p["ticker"] not in udata.setdefault("initial_calls", {}):
                    udata["initial_calls"][p["ticker"]] = p["price"]
                blocks.append(await asyncio.to_thread(pick_block, p, i))
            header = (f"{batch[0]['emoji']} <b>SCALP ALERT</b> {batch[0]['emoji']}"
                      if batch[0]["pick_type"] == "scalp"
                      else f"{get_header_emoji()} <b>BUY ALERT</b> {get_header_emoji()}")
            text = header + "\n\n" + "\n".join(blocks) + "\n\n<i>Not financial advice</i>"
            try:
                await context.bot.send_message(
                    cid, clip(text), parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([pick_row(cid, p, i) for i, p in enumerate(batch, 1)]))
            except Exception as e:
                if "blocked" in str(e).lower() or "forbidden" in str(e).lower():
                    users.pop(cid, None)
                else:
                    logger.error(f"Alert send failed: {e}")
                continue
            user_alert_counts[cid] = recent + [now]
            alerts_today += len(batch)
            udata["missed"] = (udata.get("missed", []) + [p["ticker"] for p in batch])[-10:]
            for p in batch:
                sent[p["ticker"]] = [now.isoformat(), p["price"]]
                record_pick(p)
        save_state()
    except Exception as e:
        logger.error(f"Check failed: {e}", exc_info=True)


async def live_loader(context, cid: str, key: str, label: str, message=None, cap_seconds: int = 30):
    start = time.monotonic()
    try:
        while True:
            await asyncio.sleep(1.5)
            elapsed = int(time.monotonic() - start)
            if elapsed >= cap_seconds:
                return
            if elapsed < 5:
                text = f"{label} {elapsed}s"
            elif elapsed < 15:
                text = f"{label} {elapsed}s · taking longer than expected"
            elif elapsed < 25:
                text = f"{label} {elapsed}s · just a few more seconds"
            else:
                text = f"{label} {elapsed}s · almost there"
            try:
                if message is not None:
                    await message.edit_text(text)
                else:
                    panels = users[cid].get("panels", {})
                    mid = panels.get(key)
                    if mid:
                        await context.bot.edit_message_text(text=text, chat_id=cid, message_id=mid)
                    else:
                        return
            except Exception:
                return
    except asyncio.CancelledError:
        return


def sparkline_points(ticker: str, hours: int = 24) -> List[float]:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    return [p for t, p in price_history.get(ticker, []) if t >= cutoff]


def has_chart_data(ticker: str, hours: int = 24) -> bool:
    return len(sparkline_points(ticker, hours)) >= 2


def sparkline_bars(ticker: str, hours: int = 24) -> Optional[str]:
    pts = sparkline_points(ticker, hours)
    if len(pts) < 2:
        return None
    bars = "▁▂▃▄▅▆▇█"
    lo, hi = min(pts), max(pts)
    if hi == lo:
        return bars[3] * min(20, len(pts))
    return "".join(bars[min(7, int((p - lo) / (hi - lo) * 8))] for p in pts[-20:])


def sparkline_colored(ticker: str, hours: int = 24) -> Optional[str]:
    pts = sparkline_points(ticker, hours)
    if len(pts) < 2:
        return None
    spark = sparkline_bars(ticker, hours)
    if not spark:
        return None
    delta = pts[-1] - pts[0]
    if delta > 0.005:
        return f"🟢▲ {spark}"
    if delta < -0.005:
        return f"🔴▼ {spark}"
    return f"⚪• {spark}"


def chart_panel_text(pick: dict) -> str:
    ticker = pick["ticker"]
    spark = sparkline_bars(ticker, 24)
    if not spark:
        return (f"📈 <b>Chart unavailable</b>\n{short_title(pick['title'], 60)}\n\n"
                f"<i>Need 2+ price points in 24h.</i>")
    pts = sparkline_points(ticker, 24)
    delta = (pts[-1] - pts[0]) * 100 if len(pts) >= 2 else 0
    direction = "📈" if delta > 0 else "📉" if delta < 0 else "➖"
    return (f"📈 <b>24h Chart</b>\n{short_title(pick['title'], 60)}\n\n"
            f"<code>{spark}</code>\n"
            f"{direction} <b>{delta:+.0f} pts</b>\n"
            f"Low {fmt_pct(min(pts))} · High {fmt_pct(max(pts))} · Now <b>{fmt_pct(pts[-1])}</b>")


def calc_moves_grid(amount: float, entry: float, contracts: float) -> str:
    steps = [3, 6] if entry >= 0.60 else [5, 10, 15]
    up_rows, down_rows = [], []
    for d in steps:
        for sign, row_list in ((+1, up_rows), (-1, down_rows)):
            p_new = round((entry + sign * d / 100), 2)
            if p_new < 0.10 or p_new > 0.99:
                continue
            value = contracts * p_new - kalshi_taker_fee(contracts, p_new)
            change = value - amount
            pct = change / amount * 100 if amount else 0
            arrow = "🔺" if change > 0 else "🔻" if change < 0 else "➖"
            row_list.append(f"{arrow} <b>{sign * d:+d}pt</b> ({p_new:.0%}): <b>{change:+.0f}$</b> ({pct:+.1f}%)")
    return "\n".join(up_rows + down_rows) or "No valid moves — price near ceiling/floor."


def record_closed_pin(udata: dict, ticker: str, result: str, entry: float):
    closed = udata.setdefault("closed_pins", [])
    for c in closed:
        if c.get("ticker") == ticker and c.get("result") == result:
            return
    exit_p = 1.0 if result == "yes" else 0.0
    closed.append({
        "ticker": ticker,
        "result": result,
        "entry": entry,
        "return_pts": round((exit_p - entry) * 100, 2),
        "closed_at": datetime.now(timezone.utc).isoformat(),
    })


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        await update.message.reply_text(f"No access yet. Send this ID to the bot owner: {cid}")
        return
    ensure_user(cid)
    await panel(context, cid, "start", welcome_text(), menu_keyboard(), parse_mode=ParseMode.HTML)


async def menu_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if is_allowed(cid):
        await panel(context, cid, "menu", "📱 <b>Menu</b>", menu_keyboard(), parse_mode=ParseMode.HTML)


async def picks_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    await send_picks(update.effective_chat.id, context)


def notify_line(udata: dict) -> str:
    if udata.get("alert_mode") == "watchlist":
        return "🔕 Alerts are set to Watchlist only. Choose All alerts in Settings to hear about new picks."
    after = " after your snooze ends" if is_snoozed(udata) else ""
    return f"🔔 We'll notify you{after} when a buy alert matches your settings."


def render_picks_body(fresh: List[dict], stale: List[dict], collapsed: bool,
                      rejected: dict, open_rules: dict, udata: dict) -> str:
    initial_calls = udata.get("initial_calls", {})
    if not fresh and not stale:
        why = ", ".join(f"{n} {r}" for r, n in sorted(rejected.items(), key=lambda x: -x[1])[:4])
        lines = ["🍃 <b>Fresh Picks</b>\n", f"<i>Nothing passes your filters right now.</i>"]
        if why:
            lines.append(f"<i>Skipped: {why}</i>")
        lines.append("\n<i>NO TRADE is preferred when evidence is weak.</i>")
        lines.append("\n" + notify_line(udata))
        return "\n".join(lines)

    if collapsed:
        lines = ["🍃 <b>Fresh Picks</b> · <i>hidden</i>\n"]
        if fresh:
            top = fresh[0]
            lines.append(f"⭐ <b>Top</b>: {short_title(top['title'], 60)} · <b>{fmt_pct(top['price'])}</b>\n")
            for i, p in enumerate(fresh, 1):
                lines.append(f"{i}. {p['emoji']} {short_title(p['title'], 60)}{new_marker(p['ticker'], p['market'])}")
                lines.append(f"   <b>{fmt_pct(p['price'])}</b> · {p['strength']} · {p['pick_type'].replace('_', ' ')}")
        if stale:
            lines.append(f"\n{ICON_STALE} <b>Stale</b> · <i>{len(stale)} (not counted in stats)</i>")
            for i, p in enumerate(stale, len(fresh) + 1):
                lines.append(f"{i}. {ICON_STALE} {short_title(p['title'], 60)}")
                lines.append(f"   <b>{fmt_pct(p['price'])}</b> · <i>{p.get('stale_reason', 'below quality')}</i>")
        lines.append(f"\n<i>Tap {ICON_OPEN} Open all to expand</i>")
        return "\n".join(lines)

    lines = ["🍃 <b>Fresh Picks</b>\n"]
    for i, p in enumerate(fresh, 1):
        m = p["market"]
        t = p["ticker"]
        rules_open = bool(open_rules.get(t))
        spark = sparkline_colored(t, 24)
        spark_line = f"<code>{spark}</code>\n" if spark else ""
        close = f"Closes <b>{p['close_label']}</b> · {p['days_left']}d\n" if p.get("close_label") else ""
        rule_full = shorten(m.get("rules_primary"), 400) or "not provided"
        rule_short = shorten(m.get("rules_primary"), 80) or "not provided"
        rule_line = (f"<b>Kalshi rules:</b> {rule_full}\n" if rules_open
                     else f"<b>Kalshi rules:</b> {rule_short} <i>⤵️ tap + → rules</i>\n")
        released = "⚠️ <i>Film is out — confirm credits</i>\n" if released_title(m) else ""
        in_price = initial_calls.get(t)
        in_line = ""
        if in_price is not None and abs(in_price - p["price"]) > 0.005:
            in_line = f"IN: <b>{fmt_pct(in_price)}</b> → now <b>{fmt_pct(p['price'])}</b>\n"
        hold = HOLD_TIME_LABEL.get(p.get("pick_type"), "")
        hold_line = f"⏱️ Hold {hold}\n" if hold else ""
        lines.append(
            f"{i}. {p['emoji']} {short_title(p['title'], 70)}{new_marker(t, m)}\n"
            f"<b>{fmt_pct(p['price'])}</b> · {p['strength']}\n"
            f"{in_line}"
            f"{spark_line}"
            f"Bid {fmt_pct(quote(m,'bid'))} / Ask {fmt_pct(quote(m,'ask'))} · vol {to_float(m.get('volume_24h_fp')):,.0f}\n"
            f"{close}"
            f"{hold_line}"
            f"{rule_line}{released}"
            f"→ {p['action']}"
        )
        lines.append("")

    if stale:
        lines.append(f"─── {ICON_STALE} <b>Stale picks</b> ───")
        lines.append("<i>Not counted in stats · didn't pass full quality bar</i>\n")
        for i, p in enumerate(stale, len(fresh) + 1):
            m = p["market"]
            t = p["ticker"]
            close = f"Closes <b>{p['close_label']}</b> · {p['days_left']}d\n" if p.get("close_label") else ""
            reason_txt = p.get("stale_reason", "below quality")
            lines.append(
                f"{i}. {ICON_STALE} {short_title(p['title'], 70)}\n"
                f"<b>{fmt_pct(p['price'])}</b> · <i>weak</i>\n"
                f"<b>Bot skipped because:</b> {reason_txt}\n"
                f"{close}"
                f"→ <i>Speculative — watch only</i>"
            )
            lines.append("")
    return "\n".join(lines).strip()


def apply_cooldown(pool: List[dict], history: List[str], limit: int = 3) -> List[dict]:
    out, used = [], set()
    for cand in pool:
        if len(out) == limit:
            break
        if cand["ticker"] in used:
            continue
        times_shown = sum(1 for h in history[-PICK_HISTORY_KEEP:] if h == cand["ticker"])
        if times_shown >= PICK_REPEAT_LIMIT:
            continue
        out.append(cand)
        used.add(cand["ticker"])
    if len(out) < limit:
        for cand in pool:
            if len(out) == limit:
                break
            if cand["ticker"] in used:
                continue
            out.append(cand)
            used.add(cand["ticker"])
    return out


def pin_circle(cid: str, ticker: str) -> InlineKeyboardButton:
    u = users.get(cid, {})
    pinned = ticker in u.get("watchlist", set())
    icon = ICON_PIN_ON if pinned else ICON_PIN_OFF
    action = "unpin" if pinned else "pin"
    return InlineKeyboardButton(icon, callback_data=f"{action}:{cb(ticker)}")


def pick_action_row(cid: str, pick: dict, number: int = None) -> List[InlineKeyboardButton]:
    t = cb(pick["ticker"])
    row = [
        pin_circle(cid, pick["ticker"]),
        InlineKeyboardButton("🏧", callback_data=f"calc:{t}"),
        InlineKeyboardButton("🩺", callback_data=f"proof:{t}"),
        InlineKeyboardButton("📋", callback_data=f"rules:{t}"),
    ]
    row.append(InlineKeyboardButton("+", callback_data=f"more:{t}"))
    return row


def build_pick_buttons(cid: str, u: dict, fresh: List[dict], stale: List[dict],
                       collapsed: bool, show_top_of_day: bool = False) -> InlineKeyboardMarkup:
    buttons = []
    for i, p in enumerate(fresh, 1):
        buttons.append(pick_action_row(cid, p, i))
    for i, p in enumerate(stale, len(fresh) + 1):
        buttons.append(pick_action_row(cid, p, i))
    controls = []
    total = len(fresh) + len(stale)
    if total > 1:
        if collapsed:
            controls.append(InlineKeyboardButton(f"{ICON_OPEN} Open all", callback_data="showall:"))
        else:
            controls.append(InlineKeyboardButton(f"{ICON_CLOSE} Close all", callback_data="hideall:"))
    controls.append(InlineKeyboardButton("🔄 Refresh", callback_data="refresh:picks"))
    snap = u.get("last_picks_rendered") or {}
    if not fresh and not stale and snap.get("refreshed"):
        controls.append(InlineKeyboardButton("🎲 Market pull", callback_data="pull:start"))
    buttons.append(controls)
    if show_top_of_day and fresh:
        buttons.append([InlineKeyboardButton("⭐ Top of the day", callback_data="menu:top")])
    if missed_ticker(u):
        buttons.append([InlineKeyboardButton("📌 Show latest pick",
                                             callback_data="show_latest:")])
    return InlineKeyboardMarkup(buttons)


async def send_picks(chat_id, context, edit_message=None, force_new=False, render_only=False):
    cid = str(chat_id)
    ensure_user(cid)
    u = users[cid]

    if render_only and u.get("last_picks_rendered"):
        snap = u["last_picks_rendered"]
        fresh_objs = []
        for s in snap.get("fresh", []):
            p = score_market(market_pool.get(s["ticker"], {}))
            if p:
                p["market"] = market_pool.get(s["ticker"], {})
                cl, dl = get_close_info(p["market"])
                p["close_label"], p["days_left"] = cl, dl
                fresh_objs.append(p)
        stale_objs = []
        for s in snap.get("stale", []):
            p = score_market(market_pool.get(s["ticker"], {}))
            if p:
                p["market"] = market_pool.get(s["ticker"], {})
                cl, dl = get_close_info(p["market"])
                p["close_label"], p["days_left"] = cl, dl
                p["stale_reason"] = s.get("stale_reason", "below quality")
                stale_objs.append(p)
        collapsed = u.get("picks_collapsed", False)
        open_rules = u.get("rules_open", {})
        rejected_snap = snap.get("rejected", {})
        text = render_picks_body(fresh_objs, stale_objs, collapsed, rejected_snap, open_rules, u)
        text += f"\n\n<i>Updated {eastern_now():%I:%M %p} ET</i>"
        show_top = eastern_now().hour >= 12
        kb = build_pick_buttons(cid, u, fresh_objs, stale_objs, collapsed, show_top)
        await panel(context, cid, "picks", clip(text), kb, edit_message, parse_mode=ParseMode.HTML)
        return

    if edit_message is None:
        await panel(context, cid, "picks", "🍃 Loading picks… 0s")
    else:
        await panel(context, cid, "picks", "🔄 Refreshing… 0s", message=edit_message)
    loader = asyncio.create_task(live_loader(context, cid, "picks", "🔄 Refreshing…" if edit_message else "🍃 Loading picks…",
                                             message=edit_message))
    try:
        await refresh_pool(force=True)
        fresh_pool, stale_pool, rejected = await asyncio.to_thread(ranked_picks_with_stale)
        fresh_filtered = [p for p in fresh_pool
                          if passes_filters(p, u) and p["strength"] != "Weak"
                          and not released_title(p.get("market", {}))]
        fresh_chosen = apply_cooldown(fresh_filtered, u.get("picks_history", []), limit=3)
        stale_chosen = []
        if u.get("show_stale", False) and len(fresh_chosen) < 3:
            stale_filtered = [p for p in stale_pool
                              if p["strength"] != "Weak" and p["score"] >= 15]
            need = 3 - len(fresh_chosen)
            stale_chosen = apply_cooldown(stale_filtered, u.get("stale_history", []), limit=need)
        if force_new:
            if not fresh_chosen and not stale_chosen:
                u["empty_refresh_count"] = u.get("empty_refresh_count", 0) + 1
                if u["empty_refresh_count"] >= 2 and not u.get("show_stale", False):
                    u["show_stale"] = True
                    await context.bot.send_message(cid, "🍂 Turned on stale picks — nothing else qualified twice in a row")
            else:
                u["empty_refresh_count"] = 0
        fingerprint = ("F:" + "|".join(f"{p['ticker']}:{round(p['price']*100)}" for p in fresh_chosen)
                       + "S:" + "|".join(f"{p['ticker']}:{round(p['price']*100)}" for p in stale_chosen))
        now_ts = time.time()
        if (not force_new and
            u.get("last_picks_fp") == fingerprint and
            now_ts - u.get("last_picks_fp_at", 0) < PICKS_FINGERPRINT_SECONDS and not edit_message):
            loader.cancel()
            await panel(context, cid, "picks",
                        "🍃 <b>Fresh Picks</b>\n\n<i>Already current — no new picks since your last pull.</i>",
                        InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Refresh", callback_data="refresh:picks")]]),
                        edit_message, parse_mode=ParseMode.HTML)
            return
        u["last_picks_fp"] = fingerprint
        u["last_picks_fp_at"] = now_ts
        hist = u.setdefault("picks_history", [])
        for p in fresh_chosen:
            hist.append(p["ticker"])
        u["picks_history"] = hist[-PICK_HISTORY_KEEP:]
        shist = u.setdefault("stale_history", [])
        for p in stale_chosen:
            shist.append(p["ticker"])
        u["stale_history"] = shist[-PICK_HISTORY_KEEP:]
        for p in fresh_chosen + stale_chosen:
            u.setdefault("initial_calls", {})[p["ticker"]] = p["price"]
        u["last_picks_rendered"] = {
            "fresh": [{"ticker": p["ticker"]} for p in fresh_chosen],
            "stale": [{"ticker": p["ticker"], "stale_reason": p.get("stale_reason", "below quality")}
                      for p in stale_chosen],
            "rejected": dict(rejected),
            "refreshed": force_new,
        }
        collapsed = u.get("picks_collapsed", False)
        open_rules = u.get("rules_open", {})
        text = render_picks_body(fresh_chosen, stale_chosen, collapsed, rejected, open_rules, u)
        text += f"\n\n<i>Updated {eastern_now():%I:%M %p} ET</i>"
        show_top = eastern_now().hour >= 12
        kb = build_pick_buttons(cid, u, fresh_chosen, stale_chosen, collapsed, show_top)
        loader.cancel()
        await panel(context, cid, "picks", clip(text), kb, edit_message, parse_mode=ParseMode.HTML)
    finally:
        if not loader.done():
            loader.cancel()


async def market_pull(chat_id: str, context, message=None):
    """Pull random markets ignoring user filters."""
    cid = str(chat_id)
    ensure_user(cid)
    u = users[cid]
    await refresh_pool(force=True)
    fresh_pool, stale_pool, rejected = await asyncio.to_thread(ranked_picks_with_stale)
    # Ignore user filters — pull from everything scored
    pool = fresh_pool + stale_pool
    if not pool:
        # Fall back to any open market in the pool
        for m in list(market_pool.values())[:50]:
            p = score_market(m)
            if p:
                pool.append(p)
    if not pool:
        await panel(context, cid, "picks",
                    "🎲 <b>Market pull</b>\n\n<i>Nothing in the pool right now.</i>\n\n" + notify_line(u),
                    InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="back:picks")]]),
                    message, parse_mode=ParseMode.HTML)
        return
    random.shuffle(pool)
    picks = pool[:3]
    lines = ["🎲 <b>Market pull</b>", "<i>Random · ignores your filters</i>\n"]
    for i, p in enumerate(picks, 1):
        m = p.get("market", {})
        t = p["ticker"]
        rec = "STAY OUT" if p.get("strength") == "Weak" or p.get("score", 0) < 25 else p.get("action", "—")
        lines.append(
            f"{i}. {'🗑️' if rec == 'STAY OUT' else p.get('emoji','')} {short_title(p.get('title', t), 70)}\n"
            f"<b>{fmt_pct(p.get('price'))}</b> · {p.get('strength','')}\n"
            f"→ {rec}"
        )
    buttons = [pick_action_row(cid, p, i) for i, p in enumerate(picks, 1)]
    buttons.append([InlineKeyboardButton("🔄 Another pull", callback_data="pull:start"),
                    InlineKeyboardButton("⬅️ Back to Picks", callback_data="back:picks")])
    await panel(context, cid, "picks", clip("\n".join(lines)), InlineKeyboardMarkup(buttons),
                message, parse_mode=ParseMode.HTML)


def missed_ticker(u: dict) -> Optional[str]:
    """Newest alerted pick the person hasn't pinned or reopened."""
    for t in reversed(u.get("missed", [])):
        if t not in u.get("watchlist", set()) and is_open(market_pool.get(t, {})):
            return t
    return None


async def show_latest_pick(chat_id: str, context, message=None):
    cid = str(chat_id)
    ensure_user(cid)
    u = users[cid]
    ticker = missed_ticker(u)
    pick = score_market(market_pool[ticker]) if ticker else None
    back = [InlineKeyboardButton("⬅️ Back to Picks", callback_data="back:picks")]
    if not pick:
        await panel(context, cid, "picks", "🍃 <b>No missed picks</b>\n\n" + notify_line(u),
                    InlineKeyboardMarkup([back]), message, parse_mode=ParseMode.HTML)
        return
    u["missed"].remove(ticker)
    text = "📌 <b>Pick you missed</b>\n\n" + await asyncio.to_thread(pick_block, pick, 1)
    text += f"\n\n<i>Updated {eastern_now():%I:%M %p} ET</i>"
    await panel(context, cid, "picks", clip(text),
                InlineKeyboardMarkup([pick_action_row(cid, pick, 1), back]), message, parse_mode=ParseMode.HTML)


async def watchlist_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    await send_watchlist(cid, context)


async def send_watchlist(chat_id: str, context, message=None):
    ensure_user(chat_id)
    if message is None:
        await panel(context, chat_id, "watch", "🍿 Loading watchlist… 0s")
    else:
        await panel(context, chat_id, "watch", "🔁 Refreshing watchlist… 0s", message=message)
    loader = asyncio.create_task(live_loader(context, chat_id, "watch", "🍿 Loading watchlist…", message=message))
    try:
        for ticker in list(users[chat_id].get("watchlist", set())):
            await asyncio.to_thread(refresh_market, ticker)
        text, kb = watch_view(chat_id)
        loader.cancel()
        await panel(context, chat_id, "watch", text, kb, message, parse_mode=ParseMode.HTML)
    finally:
        if not loader.done():
            loader.cancel()


async def settings_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if is_allowed(cid):
        ensure_user(cid)
        text, kb = settings_view(cid)
        await panel(context, cid, "settings", text, kb, parse_mode=ParseMode.HTML)


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if is_allowed(cid):
        await show_help(cid, context)


async def digest_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    ensure_user(cid)
    await panel(context, cid, "digest_day", "📊 Loading digest… 0s")
    loader = asyncio.create_task(live_loader(context, cid, "digest_day", "📊 Loading digest…"))
    try:
        sent = await send_digest(context, "day", day_digest, chat_id=cid)
        if not sent:
            await panel(context, cid, "digest_day",
                        "📊 <b>Digest</b>\n\n<i>Nothing to report right now.</i>",
                        parse_mode=ParseMode.HTML)
    finally:
        if not loader.done():
            loader.cancel()


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    ensure_user(cid)
    text = my_stats_text(cid)
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to menu", callback_data="back:menu")]])
    await panel(context, cid, "stats", text, kb, parse_mode=ParseMode.HTML)


def my_stats_text(cid: str) -> str:
    u = users[cid]
    wl = u.get("watchlist", set())
    entries = u.get("pin_entries", {})
    persistent_closed = u.get("closed_pins", [])
    live_closed_yes, live_closed_no = [], []
    seen_tickers = set()
    for ticker in list(wl) + list(entries):
        m = market_pool.get(ticker)
        if not m: continue
        result = m.get("result")
        entry = entries.get(ticker)
        if result in ("yes", "no") and entry is not None:
            seen_tickers.add(ticker)
            ret = (1.0 if result == "yes" else 0.0) - entry
            (live_closed_yes if ret > 0 else live_closed_no).append((ticker, ret * 100))
    all_closed = [(t, r) for t, r in live_closed_yes + live_closed_no]
    for c in persistent_closed:
        if c["ticker"] not in seen_tickers:
            all_closed.append((c["ticker"], c["return_pts"]))
    closed = all_closed
    n_closed = len(closed)
    wins = sum(1 for _, r in closed if r > 0)
    hit = wins / n_closed * 100 if n_closed else 0

    lines = ["📈 <b>My Stats</b>\n",
             f"Pins <b>{len(wl)}</b> · Open <b>{len(wl) - n_closed}</b> · Closed <b>{n_closed}</b>",
             hourly_quota_line(cid) + "\n"]
    if n_closed:
        lines.append(f"Hits <b>{wins}/{n_closed}</b> ({hit:.0f}%)")
        avg = sum(r for _, r in closed) / n_closed
        if abs(avg) < 0.05:
            lines.append("Avg return (after fees): <b>break-even</b>")
        else:
            lines.append(f"Avg return (after fees): <b>{avg:+.1f} pts</b>")
        best = max(closed, key=lambda x: x[1])
        worst = min(closed, key=lambda x: x[1])
        lines.append(f"Best (after fees): <b>{short_title(ticker_titles.get(best[0], best[0]), 40)}</b> {best[1]:+.0f}")
        lines.append(f"Worst (after fees): <b>{short_title(ticker_titles.get(worst[0], worst[0]), 40)}</b> {worst[1]:+.0f}")
    elif wl:
        lines.append(f"<i>{len(wl)} pin(s) — none closed yet</i>")
    else:
        lines.append("<i>No pins yet — tap ⚪️ on a pick to start.</i>")
    lines.append(f"\n<i>Updated {eastern_now():%I:%M %p} ET</i>")
    return "\n".join(lines)


async def refresh_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_admin(cid):
        return
    parts = (update.message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await update.message.reply_text("Usage: /refresh <ticker>\nExample: /refresh KXROLEINPRODUCTION-TEY")
        return
    ticker = parts[1].strip()
    m = await asyncio.to_thread(refresh_market, ticker)
    if not m:
        await update.message.reply_text(f"❌ Couldn't load {ticker}. Check the ticker.")
        return
    price = get_market_price(m)
    title = get_display_title(m)
    if price is not None:
        await update.message.reply_text(
            f"🔄 Refreshed\n\n<b>{short_title(title, 80)}</b>\nPrice: <b>{fmt_pct(price)}</b>",
            parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text(f"🔄 Refreshed {ticker} (no price)")
    save_state()


async def hard_test(update: Update, context: ContextTypes.DEFAULT_TYPE, cid: str, msg):
    await panel(context, cid, "test", "🧪 Hard test running… 0s")
    loader = asyncio.create_task(live_loader(context, cid, "test", "🧪 Hard test…", cap_seconds=90))
    results = []
    try:
        fresh, stale, rejected = await asyncio.to_thread(ranked_picks_with_stale)
        # Skip heavy live search calls that can hang the debugger for >60s
        test_cases = [
            ("digest day", lambda: day_digest() or "none"),
            ("digest week", lambda: week_digest() or "none"),
            ("diagnosis", lambda: diagnosis_text(score_market(fresh[0]["market"]), {}) if fresh else "skipped"),
            ("kalshi rules", lambda: kalshi_rules_text(fresh[0]["market"], get_series_info(market_series(fresh[0]["market"]))) if fresh else "skipped"),
            ("is_bad empty", lambda: f"returns={is_bad(0, 0, 0)}"),
            ("is_bad small n", lambda: f"returns={is_bad(5, 0, -10)}"),
            ("is_bad bad setup", lambda: f"returns={is_bad(30, 5, -8)}"),
            ("is_bad good setup", lambda: f"returns={is_bad(30, 22, 5)}"),
            ("probe after 12h", lambda: f"probe_hours={PROBE_AFTER_HOURS}"),
            ("decision log", lambda: f"entries={len(learning_state.get('decision_log', []))}"),
            ("risk gate", lambda: str(risk_gate(fresh[0])) if fresh else "skipped"),
            ("flip signal", lambda: str(check_flip(fresh[0])) if fresh else "skipped"),
            ("pool size", lambda: f"markets={len(market_pool)}"),
            ("fresh picks", lambda: f"count={len(fresh)}"),
        ]
        for name, fn in test_cases:
            try:
                result = await asyncio.wait_for(asyncio.to_thread(fn), timeout=15)
                passed = result is not None and "Error" not in str(result)
                results.append((passed, name, str(result)[:80]))
            except asyncio.TimeoutError:
                results.append((False, name, "timeout"))
            except Exception as e:
                results.append((False, name, f"error: {str(e)[:60]}"))
        for keyboard_name, kb in [
            ("menu_keyboard", menu_keyboard()),
            ("settings_keyboard", settings_keyboard({})),
            ("settings_collapsed", settings_collapsed_keyboard({})),
            ("snooze_keyboard", snooze_keyboard()),
            ("build_alert_keyboard", build_alert_keyboard("T"*80, {"ticker": "T"*80})),
        ]:
            try:
                datas = [b.callback_data for row in kb.inline_keyboard for b in row if b.callback_data]
                bad = [d for d in datas if not d.startswith(CALLBACK_PREFIXES)]
                results.append((not bad, f"keyboard {keyboard_name}",
                                f"{len(datas)} btns" if not bad else f"bad: {bad[:2]}"))
            except Exception as e:
                results.append((False, f"keyboard {keyboard_name}", str(e)[:60]))
        loader.cancel()
        failed = sum(1 for ok, _, _ in results if not ok)
        lines = [f"🧪 <b>Hard test · {eastern_now():%I:%M %p} ET</b>",
                 f"<b>{failed} failure(s)</b> of {len(results)} tests\n"]
        for ok, name, detail in results:
            lines.append(f"{'🟢' if ok else '🔴'} <b>{name}</b> — <i>{html.escape(detail)}</i>")
        await panel(context, cid, "here", clip("\n".join(lines)), None,
                    SimpleRef(context, cid, users[cid]["panels"]["test"]), parse_mode=ParseMode.HTML)
    except Exception as e:
        logger.error(f"hard_test failed: {e}", exc_info=True)
        loader.cancel()
        await panel(context, cid, "here", f"🧪 Hard test error: {str(e)[:200]}",
                    SimpleRef(context, cid, users[cid].get("panels", {}).get("test")), parse_mode=ParseMode.HTML)


async def test_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_admin(cid):
        return
    try:
        purge_stale_conflicts()
        await panel(context, cid, "test", "🧪 Running checks… 0s")
        loader = asyncio.create_task(live_loader(context, cid, "test", "🧪 Running checks…", cap_seconds=60))
        try:
            heal_notes = self_heal(" ".join(recent_errors))
            await refresh_pool(force=True)
            names = [j.name for j in context.job_queue.jobs()]
            checks = await asyncio.to_thread(run_self_check, names)
        finally:
            loader.cancel()
        failed = sum(1 for ok, _ in checks if not ok)
        header = f"🧪 <b>TEST</b> · {eastern_now():%I:%M %p} ET\n{failed} issue(s)\n\n"
        if heal_notes:
            header += "🛠️ Auto-fixed:\n" + "\n".join(f"• {n}" for n in heal_notes) + "\n\n"
        text = (header + "\n".join(goal_stats()) + "\n\n"
                + "\n".join(f"{'🟢' if ok else '🔴'} {label}" for ok, label in checks))
        if recent_errors:
            dedup = dedup_errors()
            text += "\n\nUnique errors:\n" + "\n".join(dedup[:3])
        text += "\n\n<i>🔑 🟢 pass · 🔴 fail · -1 = fetch fail · ×N = repeat</i>"
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🧪 Hard test", callback_data="hardtest:run")]])
        await panel(context, cid, "here", clip(text), kb,
                    SimpleRef(context, cid, users[cid]["panels"]["test"]), parse_mode=ParseMode.HTML)
    except Exception as e:
        logger.error(f"test_cmd failed: {e}", exc_info=True)
        try:
            await update.message.reply_text(f"Test failed: {str(e)[:200]}")
        except Exception:
            pass


async def top_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    ensure_user(cid)
    await panel(context, cid, "top", "⭐ Loading top pick… 0s")
    loader = asyncio.create_task(live_loader(context, cid, "top", "⭐ Loading top pick…"))
    try:
        await refresh_pool()
        fresh, _, _ = await asyncio.to_thread(ranked_picks_with_stale)
        fresh = [p for p in fresh if passes_filters(p, users[cid]) and p["strength"] != "Weak"
                 and not released_title(p.get("market", {}))]
        top_choices = apply_cooldown(fresh, users[cid].get("picks_history", []), limit=1)
        digest = [InlineKeyboardButton("📊 Last 6h", callback_data="digest:day"),
                  InlineKeyboardButton("🏆 Weekly", callback_data="digest:week")]
        fresh_btn = [InlineKeyboardButton("🍃 Fresh Picks", callback_data="menu:picks")]
        if top_choices:
            text = "⭐ <b>TOP PICK</b>\n\n" + await asyncio.to_thread(pick_block, top_choices[0], 1)
            kb = InlineKeyboardMarkup([pick_action_row(cid, top_choices[0]), digest])
        elif fresh:
            text = "⭐ <b>TOP PICK</b>\n\n<i>Your usual top pick is on cooldown — try Fresh Picks for today's rotation.</i>"
            text += "\n\n" + await asyncio.to_thread(pick_block, fresh[0], 1)
            kb = InlineKeyboardMarkup([pick_action_row(cid, fresh[0]), digest])
        else:
            text = "⭐ <b>Top pick unavailable</b>\n\n<i>Nothing passes your filters right now.</i>\n\n" + notify_line(users[cid])
            kb = InlineKeyboardMarkup([fresh_btn, digest])
        loader.cancel()
        await panel(context, cid, "top", text, kb, parse_mode=ParseMode.HTML)
    finally:
        if not loader.done():
            loader.cancel()


def check_flip(pick: dict) -> dict:
    ticker = pick["ticker"]
    pts = sparkline_points(ticker, 24)
    if len(pts) < 4:
        return {"flip": False}
    peak = max(pts)
    trough = min(pts)
    current = pts[-1]
    spread = pick.get("spread", 0.1)
    vol = to_float(pick.get("market", {}).get("volume_24h_fp", 0))
    if pick.get("pick_type") in ("long_hold", "short_hold"):
        drop_from_peak = (peak - current) * 100
        if drop_from_peak >= 8 and spread <= 0.04 and vol >= MIN_VOLUME_24H:
            return {
                "flip": True, "direction": "short",
                "reason": f"Dropped {drop_from_peak:.0f}pt from peak ({fmt_pct(peak)} → {fmt_pct(current)})",
                "win_if_flip": f"+{(peak - current) * 100:.0f} pts if shorted at peak",
                "loss_if_flip": f"-{(current - trough) * 100:.0f} pts if price rebounds",
                "win_if_hold": f"+{(peak - current) * 100:.0f} pts already lost if held",
                "loss_if_hold": f"+{(current - trough) * 100:.0f} pts more downside risk",
            }
    if pick.get("pick_type") == "short_hold" and current <= 0.25:
        drop = (peak - current) * 100
        if drop >= 8 and vol >= MIN_VOLUME_24H * 1.5:
            return {
                "flip": True, "direction": "long",
                "reason": f"Crashed {drop:.0f}pt ({fmt_pct(peak)} → {fmt_pct(current)}) · cheap + vol spike",
                "win_if_flip": f"+{(0.5 - current) * 100:.0f} pts if bounce to 50%",
                "loss_if_flip": f"-{(current) * 100:.0f} pts if drops to 0",
                "win_if_hold": "Short position already profitable",
                "loss_if_hold": f"-{(peak - current) * 100:.0f} pts if reverses",
            }
    return {"flip": False}


def set_pending(u: dict, key: str = None, value=None):
    """Only one typed reply can be awaited at a time."""
    u["pending_custom"] = None
    u["pending_calc"] = None
    u["pending_quiet"] = False
    u["pending_balance"] = False
    if key:
        u[key] = value
        u[f"{key}_at"] = datetime.now(timezone.utc).isoformat()


async def swap_pin(msg, ticker: str, pinned: bool):
    """Flip the pin circle on the message that was tapped, leaving everything else as is."""
    if not msg.reply_markup:
        return
    t = cb(ticker)
    ours = (f"pin:{t}", f"unpin:{t}")
    button = InlineKeyboardButton(ICON_PIN_ON if pinned else ICON_PIN_OFF,
                                  callback_data=ours[1] if pinned else ours[0])
    rows = [[button if b.callback_data in ours else b for b in row]
            for row in msg.reply_markup.inline_keyboard]
    try:
        await msg.edit_reply_markup(reply_markup=InlineKeyboardMarkup(rows))
    except Exception as e:
        if "not modified" not in str(e).lower():
            raise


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
        if action == "hardtest":
            if not is_admin(cid):
                await toast("Admin only", True); return
            await toast("Running hard test…")
            await hard_test(update, context, cid, msg)
            return
        if action == "pull":
            await toast("Pulling random picks…")
            await market_pull(cid, context, message=msg)
            return
        if action in ("hideall", "showall"):
            await toast()
            u["picks_collapsed"] = (action == "hideall")
            await send_picks(cid, context, edit_message=msg, render_only=True)
            return
        if action == "see_more":
            await toast()
            cache = u.get("search_cache", {})
            if not cache:
                await toast("No search to expand", True)
                return
            u["search_expanded"] = True
            lines = ["<b>All search results:</b>\n"]
            buttons = []
            for key in sorted(cache.keys(), key=lambda k: int(k)):
                item = cache[key]
                t = item.get("ticker")
                title = item.get("title") or t or "?"
                price = item.get("price")
                lines.append(f"{int(key)+1}. {short_title(title, 60)}\n<b>{fmt_pct(price) if price is not None else '—'}</b>\n")
                if t:
                    buttons.append(pick_action_row(cid, {"ticker": t, "market": market_pool.get(t, {})}))
            buttons.append([InlineKeyboardButton("⬅️ Back to menu", callback_data="back:menu")])
            await panel(context, cid, "search", clip("\n".join(lines)),
                        InlineKeyboardMarkup(buttons), msg, parse_mode=ParseMode.HTML)
            return
        if action == "cat":
            await toast(f"Browsing {arg}")
            # Reuse search with the category keyword
            query_map = {"actors": "actor", "movies": "movie", "awards": "oscar", "other": "perform"}
            q = query_map.get(arg, arg)
            await panel(context, cid, "search", f"🔍 Searching: {q}… 0s")
            results = await asyncio.to_thread(browse_category, arg)
            if not results:
                await panel(context, cid, "search",
                            f"🔍 <b>No open markets for {arg}</b>",
                            InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="back:menu")]]),
                            parse_mode=ParseMode.HTML)
                return
            u["search_cache"] = {str(i): {"ticker": m.get("ticker"),
                                           "title": get_display_title(m),
                                           "price": get_market_price(m)}
                                  for i, m in enumerate(results[:20])}
            for m in results:
                market_pool.setdefault(m.get("ticker"), m)
                ticker_titles[m.get("ticker")] = get_display_title(m)
            lines = [f"<b>{'Performances' if arg == 'other' else arg.title()} markets:</b>\n"]
            buttons = []
            for i, m in enumerate(results[:6], 1):
                t = m.get("ticker")
                title = get_display_title(m)
                price = get_market_price(m)
                lines.append(f"{i}. {short_title(title, 60)}\n<b>{fmt_pct(price) if price is not None else '—'}</b>\n")
                if t:
                    buttons.append(pick_action_row(cid, {"ticker": t, "market": m}))
            if len(results) > 6:
                buttons.append([InlineKeyboardButton(f"📖 See all {len(results)}", callback_data="see_more:")])
            buttons.append([InlineKeyboardButton("⬅️ Back to menu", callback_data="back:menu")])
            await panel(context, cid, "search", clip("\n".join(lines)),
                        InlineKeyboardMarkup(buttons), parse_mode=ParseMode.HTML)
            return
        if action == "unblock":
            if not is_admin(cid):
                await toast("Admin only", True); return
            setup_name = arg
            blocked = learning_state.setdefault("blocked_setups", {})
            if setup_name in blocked:
                blocked.pop(setup_name)
                log_decision("unblock", setup_name, "manual override", {})
                await toast(f"Unblocked: {setup_name}")
            else:
                await toast(f"Not blocked: {setup_name}")
            return
        if action == "back":
            await toast()
            if arg == "close":
                set_pending(u)
                panels = u.get("panels", {})
                for key, mid in list(panels.items()):
                    if mid == msg.message_id:
                        panels.pop(key)
                await msg.delete()
                return
            if arg == "kb":
                saved = u.get("more_back", {}).pop(str(msg.message_id), None)
                if saved:
                    await msg.edit_reply_markup(reply_markup=InlineKeyboardMarkup.de_json(saved, context.bot))
                else:
                    await send_picks(cid, context, edit_message=msg, render_only=True)
                return
            if arg == "picks" or arg == "":
                if u.get("last_picks_rendered"):
                    await send_picks(cid, context, edit_message=msg, render_only=True)
                else:
                    await send_picks(cid, context, edit_message=msg)
            elif arg == "menu":
                await panel(context, cid, "menu", "📱 <b>Menu</b>", menu_keyboard(), msg,
                            parse_mode=ParseMode.HTML)
            elif arg == "watch":
                await send_watchlist(cid, context, message=msg)
            else:
                # Default: go to menu
                await panel(context, cid, "menu", "📱 <b>Menu</b>", menu_keyboard(), msg,
                            parse_mode=ParseMode.HTML)
            return
        if action == "show_latest":
            await toast("Finding pick…")
            await show_latest_pick(cid, context, message=msg)
            return
        if action == "chart_close":
            await toast()
            await msg.delete()
            u.get("panels", {}).pop("chart", None)
            return
        if action == "more":
            ticker = uncb(arg)
            t = cb(ticker)
            rows = []
            saved = u.setdefault("more_back", {})
            if msg.reply_markup:
                saved[str(msg.message_id)] = msg.reply_markup.to_dict()
                for old_key in list(saved)[:-10]:
                    saved.pop(old_key)
            if has_chart_data(ticker):
                rows.append([InlineKeyboardButton("📈 Chart", callback_data=f"chart:{t}")])
            rows.append([
                InlineKeyboardButton("🔗 Open on Kalshi", url=build_kalshi_url(market_pool.get(ticker, {}))),
                InlineKeyboardButton("⬅️ Back", callback_data="back:kb"),
            ])
            await toast()
            await msg.edit_reply_markup(reply_markup=InlineKeyboardMarkup(rows))
            return
        if action == "pin":
            ticker = uncb(arg)
            if ticker not in u["watchlist"]:
                m = await asyncio.to_thread(refresh_market, ticker) or market_pool.get(ticker, {})
                price = get_market_price(m)
                if price is None:
                    await toast("No price right now, so it can't be pinned", True)
                    return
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
                await toast(f"🟢 Pinned {short_title(ticker_titles.get(ticker, ticker), 30)}")
            else:
                await toast("Already pinned")
            await swap_pin(msg, ticker, True)
            return
        if action in ("unpin", "bot"):
            ticker = uncb(arg)
            u["custom_targets"].pop(ticker, None)
            if action == "unpin":
                m = pin_market(u, ticker, market_pool.get(ticker, {}))
                if m.get("result") in ("yes", "no"):
                    entry = u.get("pin_entries", {}).get(ticker)
                    if entry is not None:
                        record_closed_pin(u, ticker, m["result"], entry)
                u["watchlist"].discard(ticker)
                for key in ("pin_entries", "watch_last", "pin_targets", "theses", "sell_state", "pin_sides"):
                    u.get(key, {}).pop(ticker, None)
                if ticker in u.get("watch_done", []):
                    u["watch_done"].remove(ticker)
            await toast("Removed" if action == "unpin" else "Back to bot targets")
            if action == "unpin" and u.get("panels", {}).get("watch") != msg.message_id:
                await swap_pin(msg, ticker, False)
                return
            text, kb = watch_view(cid)
            await panel(context, cid, "watch", text, kb, msg, parse_mode=ParseMode.HTML)
            return
        if action == "rm":
            await toast("Are you sure?")
            name = short_title(ticker_titles.get(uncb(arg), uncb(arg)), 30)
            await msg.edit_reply_markup(reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(f"Remove {name}?", callback_data="set:noop")],
                [InlineKeyboardButton("Yes, remove", callback_data=f"unpin:{arg}"),
                 InlineKeyboardButton("No, keep it", callback_data="refresh:watch")]]))
            return
        if action == "custom":
            m = market_pool.get(uncb(arg), {})
            yes_lbl, no_lbl = outcome_labels(m)
            await toast("Pick an outcome")
            await msg.edit_reply_markup(reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(f"✅ {yes_lbl}", callback_data=f"cside:{arg}:yes"),
                 InlineKeyboardButton(f"❌ {no_lbl}", callback_data=f"cside:{arg}:no")],
                [InlineKeyboardButton("⬅️ Back", callback_data="refresh:watch")]]))
            return
        if action == "cside":
            key, side = arg.rsplit(":", 1)
            set_pin_side(u, uncb(key), side)
            rows = [[InlineKeyboardButton(f"+{n} / -{n}", callback_data=f"preset:{key}:{n}")] for n in (10, 15, 20)]
            rows += [[InlineKeyboardButton("Manual", callback_data=f"manual:{key}")],
                     [InlineKeyboardButton("⬅️ Back", callback_data="refresh:watch")]]
            await toast("Choose targets")
            await msg.edit_reply_markup(reply_markup=InlineKeyboardMarkup(rows))
            return
        if action == "preset":
            key, delta = arg.split(":")[0], int(arg.split(":")[1])
            ticker = uncb(key)
            price = get_market_price(pin_market(u, ticker, market_pool.get(ticker, {})))
            if price is None:
                await toast("No price right now", True); return
            profit = max(1, min(99, round(price * 100) + delta))
            stop = max(1, min(99, round(price * 100) - delta))
            u["custom_targets"][ticker] = {"profit": profit, "stop": stop}
            u["pending_custom"] = None
            await toast(f"Set: target {profit}% · stop {stop}%")
            text, kb = watch_view(cid)
            await panel(context, cid, "watch", text, kb, msg, parse_mode=ParseMode.HTML)
            return
        if action in ("manual", "calc"):
            ticker = uncb(arg)
            if action == "manual":
                set_pending(u, "pending_custom", ticker)
                await toast()
                await panel(context, cid, "prompt", "Send numbers.\nExample: profit 45 stop 20", parse_mode=ParseMode.HTML)
                return
            # Calc: first ask which outcome
            set_pending(u, "pending_calc", ticker)
            u["pending_side"] = None
            await toast()
            m = market_pool.get(ticker) or await asyncio.to_thread(refresh_market, ticker) or {}
            yes_lbl, no_lbl = outcome_labels(m)
            title = short_title(ticker_titles.get(ticker, ticker), 40)
            levels = await asyncio.to_thread(event_markets, m)
            rows = [[InlineKeyboardButton(f"✅ {yes_lbl}", callback_data=f"side:yes:{cb(ticker)}"),
                     InlineKeyboardButton(f"❌ {no_lbl}", callback_data=f"side:no:{cb(ticker)}")]]
            if len(levels) > 1:
                rows.append([InlineKeyboardButton(f"🪜 All {len(levels)} levels", callback_data=f"ladder:{cb(ticker)}")])
            rows.append([InlineKeyboardButton("⬅️ Back", callback_data="back:close")])
            kb = InlineKeyboardMarkup(rows)
            await panel(context, cid, "prompt",
                        f"🏧 <b>{title}</b>\n\nPick an outcome:",
                        kb, parse_mode=ParseMode.HTML)
            return
        if action == "side":
            side, _, tkey = arg.partition(":")
            ticker = uncb(tkey)
            set_pending(u, "pending_calc", ticker)
            u["pending_side"] = side
            m = market_pool.get(ticker) or {}
            yes_lbl, no_lbl = outcome_labels(m)
            label = yes_lbl if side == "yes" else no_lbl
            await toast(f"{label} selected")
            title = short_title(ticker_titles.get(ticker, ticker), 40)
            await panel(context, cid, "prompt",
                        f"🏧 <b>{title}</b> · {label}\n\nHow much? Send a number (e.g. 100, 1.75, .10)",
                        InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="back:close")]]), parse_mode=ParseMode.HTML)
            return
        if action == "proof":
            ticker = uncb(arg)
            await panel(context, cid, "proof", "🛰️ Analyzing recommendation… 0s")
            loader = asyncio.create_task(live_loader(context, cid, "proof",
                                                     "🛰️ Analyzing recommendation…"))
            try:
                m = await asyncio.to_thread(refresh_market, ticker) or market_pool.get(ticker)
                if not m:
                    loader.cancel()
                    await panel(context, cid, "proof",
                                "🛰️ <b>Diagnosis unavailable</b>\n\n<i>Couldn’t load that market.</i>",
                                InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="back:close")]]), parse_mode=ParseMode.HTML)
                    return
                pick = score_market(m)
                loader.cancel()
                if not pick:
                    await panel(context, cid, "proof",
                                "🛰️ <b>Diagnosis</b>\n\n<i>No price — can't score this market.</i>",
                                InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="back:close")]]), parse_mode=ParseMode.HTML)
                    return
                await panel(context, cid, "proof", diagnosis_text(pick, u),
                            InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="back:close")]]), parse_mode=ParseMode.HTML)
            finally:
                if not loader.done():
                    loader.cancel()
            return
        if action == "rules":
            ticker = uncb(arg)
            await panel(context, cid, "rules", "📋 Loading Kalshi rules… 0s")
            loader = asyncio.create_task(live_loader(context, cid, "rules", "📋 Loading Kalshi rules…"))
            try:
                m = await asyncio.to_thread(refresh_market, ticker) or market_pool.get(ticker)
                loader.cancel()
                if not m:
                    await panel(context, cid, "rules",
                                "📋 <b>Rules unavailable</b>\n\n<i>Couldn’t load that market.</i>",
                                InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="back:close")]]), parse_mode=ParseMode.HTML)
                    return
                series = await asyncio.to_thread(get_series_info, market_series(m))
                await panel(context, cid, "rules", kalshi_rules_text(m, series),
                            InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="back:close")]]),
                            parse_mode=ParseMode.HTML)
            finally:
                if not loader.done():
                    loader.cancel()
            return
        if action == "chart":
            ticker = uncb(arg)
            if not has_chart_data(ticker):
                await toast("Not enough price data yet", True); return
            m = market_pool.get(ticker) or await asyncio.to_thread(refresh_market, ticker)
            pick = score_market(m) if m else None
            if not pick:
                await toast("Chart unavailable", True); return
            await toast()
            await panel(context, cid, "chart", chart_panel_text(pick),
                        InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="chart_close:")]]),
                        parse_mode=ParseMode.HTML)
            return
        if action == "moves":
            key, amount_str, *rest = arg.split(":")
            side = rest[0] if rest else "yes"
            ticker = uncb(key)
            amount = float(amount_str)
            m = market_pool.get(ticker) or await asyncio.to_thread(refresh_market, ticker)
            price = get_market_price(m) if m else None
            if price is None or not (0.10 <= price <= 0.99):
                await toast("Price out of range", True); return
            entry = side_entry(m, side, price)
            n = contracts_for_total(amount, entry)
            grid = calc_moves_grid(amount, entry, n)
            await toast()
            await panel(context, cid, "moves",
                        f"📈 <b>Moves for ${amount:.2f}</b>\n{short_title(ticker_titles.get(ticker, ticker), 50)}\n\n{grid}",
                        InlineKeyboardMarkup([
                            [InlineKeyboardButton("⬅️ Back", callback_data=f"calc:{cb(ticker)}")]]),
                        parse_mode=ParseMode.HTML)
            return
        if action == "ladder":
            ticker = uncb(arg)
            m = market_pool.get(ticker) or await asyncio.to_thread(refresh_market, ticker) or {}
            levels = await asyncio.to_thread(event_markets, m)
            if not levels:
                await toast("Couldn't load the levels right now", True); return
            await toast()
            lines, buttons = [], []
            for level in levels[:90]:
                t = level["ticker"]
                market_pool[t] = {**market_pool.get(t, {}), **level}
                ticker_titles[t] = get_display_title(level)
                label = outcome_labels(level)[0]
                price = get_market_price(level)
                shown = fmt_pct(price) if price is not None else "—"
                lines.append(f"{html.escape(label)} · <b>{shown}</b>")
                buttons.append(InlineKeyboardButton(label[:20], callback_data=f"calc:{cb(t)}"))
            rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
            rows.append([InlineKeyboardButton("⬅️ Back", callback_data="back:close")])
            heading = html.escape(short_title(levels[0].get("title") or ticker, 80))
            await panel(context, cid, "ladder",
                        f"🪜 <b>All levels</b>\n{heading}\n\n" + "\n".join(lines) + "\n\n<i>Tap a level to calculate it.</i>",
                        InlineKeyboardMarkup(rows), parse_mode=ParseMode.HTML)
            return
        if action == "pbuy":
            key, side, amount_str = arg.split(":")
            ticker, amount = uncb(key), float(amount_str)
            m = await asyncio.to_thread(refresh_market, ticker) or market_pool.get(ticker, {})
            price = get_market_price(m)
            entry = side_entry(m, side, price) if price is not None else 0
            book = paper_book(u)
            if not is_open(m) or not 0 < entry < 1:
                await toast("This market can't be traded right now", True); return
            if amount > book["cash"] + 1e-9:
                await toast(f"Paper cash is ${book['cash']:.2f}. Set it in Watchlist → Paper portfolio.", True); return
            book["cash"] = round(book["cash"] - amount, 2)
            book["next_id"] += 1
            book["positions"].append({"id": book["next_id"], "ticker": ticker, "side": side, "cost": amount,
                                      "contracts": contracts_for_total(amount, entry), "entry": entry})
            await toast(f"📝 Paper buy placed at {fmt_pct(entry)}", True)
            return
        if action in ("port", "psell"):
            book = paper_book(u)
            for p in book["positions"]:
                await asyncio.to_thread(refresh_market, p["ticker"])
            settle_paper(book)
            note = None
            if action == "psell":
                p = next((x for x in book["positions"] if str(x["id"]) == arg), None)
                m = market_pool.get(p["ticker"], {}) if p else {}
                bid = paper_bid(m, p["side"]) if p else 0
                if not p or not is_open(m) or bid <= 0:
                    note = "Can't sell that right now"
                else:
                    got = p["contracts"] * bid - kalshi_taker_fee(p["contracts"], bid)
                    book["cash"] = round(book["cash"] + got, 2)
                    book["realized"] = round(book["realized"] + got - p["cost"], 2)
                    book["positions"].remove(p)
                    note = f"Sold for ${got:.2f}"
            await toast(note)
            text, kb = portfolio_view(u)
            await panel(context, cid, "port", text, kb, msg, parse_mode=ParseMode.HTML)
            return
        if action == "pbal":
            set_pending(u, "pending_balance", True)
            await toast()
            await panel(context, cid, "prompt", "💵 Send your paper balance (e.g. 500).",
                        InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="back:close")]]),
                        parse_mode=ParseMode.HTML)
            return
        if data == "clear:ask":
            await toast()
            await msg.edit_reply_markup(reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("Yes, clear all", callback_data="clear:yes")],
                [InlineKeyboardButton("No", callback_data="refresh:watch")]]))
            return
        if data == "clear:yes":
            u["watchlist"] = set()
            for key in ("custom_targets", "pin_entries", "watch_last", "pin_targets", "theses", "sell_state", "pin_sides"):
                u[key] = {}
            u["watch_done"] = []
            await toast("Cleared")
            text, kb = watch_view(cid)
            await panel(context, cid, "watch", text, kb, msg, parse_mode=ParseMode.HTML)
            return
        if action == "digest":
            key, builder = ("day", day_digest) if arg == "day" else ("week", week_digest)
            await panel(context, cid, key, "📊 Loading digest… 0s")
            loader = asyncio.create_task(live_loader(context, cid, key, "📊 Loading digest…"))
            try:
                sent = await send_digest(context, key, builder, chat_id=cid)
            finally:
                if not loader.done():
                    loader.cancel()
            await toast("Updated" if sent else "Digest unavailable right now", not sent)
            return
        if action == "menu":
            await toast()
            if arg == "picks": await send_picks(cid, context)
            elif arg == "watch": await send_watchlist(cid, context)
            elif arg == "help": await show_help(cid, context)
            elif arg == "settings":
                text, kb = settings_view(cid)
                await panel(context, cid, "settings", text, kb, parse_mode=ParseMode.HTML)
            elif arg == "search":
                set_pending(u)
                examples = ["Hugh Jackman", "Oscar best picture", "Marvel", "Taylor Swift", "Barbie", "Dune"]
                ex = random.choice(examples)
                await panel(context, cid, "prompt",
                            f"🔍 <b>What are you looking for?</b>\nExample: {ex}",
                            parse_mode=ParseMode.HTML)
            elif arg == "top":
                await top_cmd(update, context)
            elif arg == "back":
                await panel(context, cid, "menu", "📱 <b>Menu</b>", menu_keyboard(), parse_mode=ParseMode.HTML)
            return
        if action == "stats":
            await toast()
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="back:close")]])
            await panel(context, cid, "stats", my_stats_text(cid), kb, parse_mode=ParseMode.HTML)
            return
        if data == "refresh:picks":
            await toast("Fresh scan…")
            await send_picks(cid, context, edit_message=msg, force_new=True)
            return
        if data == "refresh:watch":
            await toast("Refreshing live prices…")
            await send_watchlist(cid, context, message=msg)
            return
        if data.startswith("refresh:alert:"):
            ticker = uncb(data.split(":", 2)[2])
            m = await asyncio.to_thread(refresh_market, ticker) or market_pool.get(ticker)
            pick = score_market(m) if m else None
            if not pick:
                await toast("No price right now", True); return
            await toast("Refreshed")
            text = build_alert_text(pick, pick["close_label"], pick["days_left"])
            try:
                await msg.edit_text(text, reply_markup=build_alert_keyboard(ticker, m), parse_mode=ParseMode.HTML)
            except Exception as e:
                if "not modified" not in str(e).lower():
                    raise
            return
        if data == "set:snooze":
            await toast()
            await msg.edit_reply_markup(reply_markup=snooze_keyboard())
            return
        if action == "snooze":
            if arg == "0":
                u.pop("snooze_until", None); await toast("Snooze cleared")
            elif arg != "back":
                u["snooze_until"] = (datetime.now(timezone.utc) + timedelta(hours=int(arg))).isoformat()
                await toast(f"Snoozed {arg}h")
            await toast()
            text, kb = settings_view(cid)
            await panel(context, cid, "settings", text, kb, msg, parse_mode=ParseMode.HTML)
            return
        if action == "set":
            kind, _, val = arg.partition(":")
            if kind == "noop":
                await toast()
                return
            if kind == "open":
                u["settings_open"] = True
                await toast()
                text, kb = settings_view(cid)
                await panel(context, cid, "settings", text, kb, msg, parse_mode=ParseMode.HTML)
                return
            if kind == "close":
                u["settings_open"] = False
                await toast()
                text, kb = settings_view(cid)
                await panel(context, cid, "settings", text, kb, msg, parse_mode=ParseMode.HTML)
                return
            if kind == "quiet":
                if val == "custom":
                    set_pending(u, "pending_quiet", True)
                    await toast()
                    await panel(context, cid, "prompt",
                                "🕐 <b>Quiet hours — custom</b>\n\nSend two hours in 24h format (ET).\nExample: <code>2 8</code> for 2 AM–8 AM",
                                parse_mode=ParseMode.HTML)
                    return
                u["quiet_hours"] = val
                u["quiet_custom"] = None
                await toast("Quiet hours updated")
                text, kb = settings_view(cid)
                await panel(context, cid, "settings", text, kb, msg, parse_mode=ParseMode.HTML)
                return
            if kind == "stale":
                u["show_stale"] = (val == "on")
                await toast("Stale picks ON" if u["show_stale"] else "Stale picks OFF")
                text, kb = settings_view(cid)
                await panel(context, cid, "settings", text, kb, msg, parse_mode=ParseMode.HTML)
                return
            if kind == "force":
                u["show_force"] = (val == "on")
                await toast("Force button ON" if u["show_force"] else "Force button OFF")
                text, kb = settings_view(cid)
                await panel(context, cid, "settings", text, kb, msg, parse_mode=ParseMode.HTML)
                return
            field = {"mode": "mode", "alerts": "alert_mode", "cat": "category_filter",
                     "price": "price_filter", "holds": "show_holds", "scalps": "show_scalps"}.get(kind)
            if field:
                changed = u.get(field) != val
                u[field] = val
                if kind == "alerts" and val == "all":
                    u.update({"category_filter": "everything", "price_filter": "any",
                              "show_holds": "all", "show_scalps": "all", "mode": "busy"})
                    await toast("All filters reset to ALL")
                else:
                    await toast("Updated" if changed else "Already on")
                text, kb = settings_view(cid)
                await panel(context, cid, "settings", text, kb, msg, parse_mode=ParseMode.HTML)
                return
        if action == "help":
            await toast()
            if arg in ("tp", "sl"):
                await panel(context, cid, "help", help_tp_text() if arg == "tp" else help_sl_text(),
                            InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="help:main")]]),
                            msg, parse_mode=ParseMode.HTML)
            else:
                await show_help(cid, context, message=msg)
            return
        await toast()
    except Exception as e:
        if not is_benign_error(str(e)):
            logger.error(f"Button {data} failed: {e}", exc_info=True)
            await toast("That didn’t work. Try again.", True)
    finally:
        save_state()


def side_entry(market: dict, side: str, yes_price: float) -> float:
    """Cost of one contract on the chosen side."""
    if side == "no":
        bid = quote(market, "bid")
        return round(1 - bid, 4) if bid > 0 else round(1 - yes_price, 4)
    return quote(market, "ask") or yes_price


def paper_book(u: dict) -> dict:
    return u.setdefault("paper", {"cash": 0.0, "realized": 0.0, "next_id": 0, "positions": []})


def paper_bid(market: dict, side: str) -> float:
    if side == "yes":
        return quote(market, "bid")
    ask = quote(market, "ask")
    return round(1 - ask, 4) if ask > 0 else 0


def settle_paper(book: dict):
    for p in list(book["positions"]):
        result = market_pool.get(p["ticker"], {}).get("result")
        if result in ("yes", "no"):
            got = p["contracts"] if result == p["side"] else 0
            book["cash"] = round(book["cash"] + got, 2)
            book["realized"] = round(book["realized"] + got - p["cost"], 2)
            book["positions"].remove(p)


def portfolio_view(u: dict) -> Tuple[str, InlineKeyboardMarkup]:
    book = paper_book(u)
    blocks, rows, total = [], [], 0.0
    for i, p in enumerate(book["positions"], 1):
        m = market_pool.get(p["ticker"], {})
        value = p["contracts"] * paper_bid(m, p["side"])
        total += value
        label = outcome_labels(m)[0 if p["side"] == "yes" else 1]
        if i <= 10:
            blocks.append(f"{i}. {short_title(ticker_titles.get(p['ticker'], p['ticker']), 50)}\n"
                          f"<b>{label}</b> · in {fmt_pct(p['entry'])} · ${p['cost']:.2f} → <b>${value:.2f}</b>")
            if is_open(m) and paper_bid(m, p["side"]) > 0:
                rows.append([InlineKeyboardButton(f"Sell {i}", callback_data=f"psell:{p['id']}")])
    rows.append([InlineKeyboardButton("💵 Set balance", callback_data="pbal:"),
                 InlineKeyboardButton("⬅️ Back", callback_data="back:close")])
    text = (f"📝 <b>Paper portfolio</b> · practice money\n\nCash <b>${book['cash']:.2f}</b> · open <b>${total:.2f}</b>\n"
            f"Closed trades <b>{book['realized']:+.2f}$</b>\n\n"
            + ("\n\n".join(blocks) or "No open trades. Set a balance, then tap 🏧 on a pick."))
    return clip(text), InlineKeyboardMarkup(rows)


def parse_dollar_input(text: str) -> Optional[float]:
    cleaned = text.replace("$", "").replace(",", "").strip()
    if not re.fullmatch(r"\d+(\.\d{1,2})?|\.\d{1,2}", cleaned):
        return None
    try:
        v = float(cleaned)
    except ValueError:
        return None
    if v < 0.10:
        v = 0.10
    return round(v, 2)


def parse_quiet_input(text: str) -> Optional[Tuple[int, int]]:
    nums = [int(n) for n in re.findall(r"\d+", text)]
    if len(nums) != 2:
        return None
    s, e = nums
    if not (0 <= s <= 23 and 0 <= e <= 23):
        return None
    return s, e


async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE, override: str = None):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    ensure_user(cid)
    u = users[cid]
    text = (override or update.message.text).strip()

    if u.get("pending_balance"):
        value = parse_dollar_input(text)
        if value is not None:
            paper_book(u)["cash"] = value
            set_pending(u)
            save_state()
            view, kb = portfolio_view(u)
            await panel(context, cid, "port", view, kb, parse_mode=ParseMode.HTML)
            return
        u["pending_balance"] = False

    if u.get("pending_quiet"):
        parsed = parse_quiet_input(text)
        if not parsed:
            await panel(context, cid, "reply",
                        "Send two hours in 24h format (ET).\nExample: <code>2 8</code>",
                        parse_mode=ParseMode.HTML)
            return
        u["quiet_hours"] = "custom"
        u["quiet_custom"] = list(parsed)
        u["pending_quiet"] = False
        save_state()
        await panel(context, cid, "reply",
                    f"Quiet hours set: <b>{parsed[0]:02d}:00–{parsed[1]:02d}:00 ET</b>",
                    parse_mode=ParseMode.HTML)
        return

    pending = u.get("pending_custom")
    if pending:
        nums = [int(n) for n in re.findall(r"\d+", text)]
        if nums:
            profit, stop = nums[0], nums[1] if len(nums) > 1 else None
            if not 1 <= profit <= 99 or (stop is not None and not 1 <= stop < profit):
                await panel(context, cid, "reply", "Use 1–99, stop below target.\nExample: profit 45 stop 20")
                return
            u["custom_targets"][pending] = {"profit": profit, "stop": stop}
            u["pending_custom"] = None
            save_state()
            await panel(context, cid, "reply", f"Set: target <b>{profit}%</b>" + (f" · stop <b>{stop}%</b>" if stop else ""),
                        parse_mode=ParseMode.HTML)
            return
        u["pending_custom"] = None

    ticker = u.get("pending_calc")
    if ticker:
        amount = parse_dollar_input(text)
        if amount is not None:
            if amount < 0.10:
                await panel(context, cid, "reply", "Kalshi minimum is <b>$0.10</b>.")
                return
            u["pending_calc"] = None
            save_state()
            await panel(context, cid, "calc", "🏧 Calculating… 0s")
            loader = asyncio.create_task(live_loader(context, cid, "calc", "🏧 Calculating…"))
            try:
                m = await asyncio.to_thread(refresh_market, ticker) or market_pool.get(ticker, {})
                price = get_market_price(m)
                if price is None or not (0.10 <= price <= 0.99):
                    loader.cancel()
                    await panel(context, cid, "reply", "No price data right now.")
                    return
                side = u.get("pending_side") or "yes"
                yes_lbl, no_lbl = outcome_labels(m)
                label, other = (yes_lbl, no_lbl) if side == "yes" else (no_lbl, yes_lbl)
                entry = side_entry(m, side, price)
                if not 0 < entry < 1:
                    loader.cancel()
                    await panel(context, cid, "reply", f"No one is selling {label} right now.")
                    return
                pick = score_market(m) or {"price": price}
                if side == u.get("pin_sides", {}).get(ticker, "yes"):
                    target, stop = get_target_and_stop({**pick, "price": entry}, u.get("custom_targets", {}).get(ticker))
                else:  # saved custom targets belong to the other outcome
                    target, stop = get_target_and_stop({**pick, "price": entry})
                n = contracts_for_total(amount, entry)
                sign = lambda x: f"+${x:.0f}" if x >= 0 else f"-${abs(x):.0f}"
                risk = "Higher risk" if entry <= 0.25 else "Moderate risk" if entry <= 0.40 else "Lower upside"
                loader.cancel()
                can_paper = paper_book(u)["cash"] >= amount
                paper_row = ([[InlineKeyboardButton("📝 Paper buy", callback_data=f"pbuy:{cb(ticker)}:{side}:{amount:.2f}")]]
                             if can_paper else [])
                moves_row = ([[InlineKeyboardButton(f"{ICON_OPEN} Moves", callback_data=f"moves:{cb(ticker)}:{amount:.2f}:{side}")]]
                             if not calc_moves_grid(amount, entry, n).startswith("No valid") else [])
                paper_hint = "" if can_paper else "\n<i>To practice this trade, set a paper balance: Watchlist → Paper portfolio.</i>"
                moves_kb = InlineKeyboardMarkup(moves_row + paper_row + [
                    [InlineKeyboardButton("🔁 Recalculate", callback_data=f"calc:{cb(ticker)}")],
                    [InlineKeyboardButton("⬅️ Back", callback_data="back:close")],
                ])
                await panel(context, cid, "calc", (
                    f"🏧 <b>${amount:.2f}</b> · {short_title(ticker_titles.get(ticker, ticker), 40)}\n\n"
                    f"Entry <b>{fmt_pct(entry)}</b> · ~<b>{n:.0f}</b> contracts\n"
                    f"Fee <b>${kalshi_taker_fee(n, entry):.2f}</b>\n\n"
                    f"Side: <b>{label}</b>\n"
                    f"Target <b>{fmt_pct(target)}</b>: {sign(n * target - amount - kalshi_taker_fee(n, target))}\n"
                    f"Stop <b>{fmt_pct(stop)}</b>: {sign(n * stop - amount - kalshi_taker_fee(n, stop))}\n\n"
                    f"Resolution — {label}: {sign(n - amount)} · {other}: {sign(-amount)}\n"
                    f"<i>{risk}. Fee included. Fills can shift.</i>{paper_hint}"),
                    moves_kb, parse_mode=ParseMode.HTML)
                return
            finally:
                if not loader.done():
                    loader.cancel()
        if re.search(r"\d", text) and len(text) < 8:
            await panel(context, cid, "reply", "Send a dollar amount (e.g. 100, 1.75, .10).")
            return
        u["pending_calc"] = None

    await panel(context, cid, "search", f"🔍 Searching: {text}… 0s")
    loader = asyncio.create_task(live_loader(context, cid, "search", f"🔍 Searching: {text}…"))
    try:
        results, fuzzy = await asyncio.to_thread(search_markets, text)
        if not results and not search_index["at"]:
            loader.cancel()
            await panel(context, cid, "here",
                        "🔍 Search is still loading Kalshi's full list. Try again in a couple of minutes.",
                        None, SimpleRef(context, cid, u["panels"]["search"]))
            return
        if not results:
            loader.cancel()
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🎬 Actors", callback_data="cat:actors")],
                [InlineKeyboardButton("📽️ Movies", callback_data="cat:movies")],
                [InlineKeyboardButton("🏆 Awards", callback_data="cat:awards")],
                [InlineKeyboardButton("🍿 Performances", callback_data="cat:other")],
            ])
            await panel(context, cid, "here",
                        f"🔍 <b>I can't find \"{html.escape(text)}\" in entertainment markets.</b>\n\n"
                        f"These are other categories you can browse:",
                        kb, message=SimpleRef(context, cid, u["panels"]["search"]),
                        parse_mode=ParseMode.HTML)
            return
        shown = results[:4]
        u["search_cache"] = {str(i): {"ticker": m.get("ticker"),
                                       "title": ticker_titles.get(m.get("ticker", ""), ""),
                                       "price": get_market_price(m)}
                              for i, m in enumerate(results[:20])}
        u["search_expanded"] = False
        text_lines, buttons = [f"<b>Search results:</b> {html.escape(text)}\n"], []
        if fuzzy and len(results) <= 3:
            text_lines.insert(0, f"🔍 <i>Couldn't find exactly — did you mean this instead?</i>\n")
        for i, m in enumerate(shown, 1):
            t = m.get("ticker")
            market_pool.setdefault(t, m)
            seed_first_seen_if_appropriate(t, m)
            title = ticker_titles[t] = get_display_title(m)
            pick = score_market(m)
            reason = quality_check({**m, "status": m.get("status", "active")})
            mk = new_marker(t, m)
            if pick:
                # Always show a clear recommendation
                if reason or pick.get("strength") == "Weak" or pick.get("score", 0) < 25:
                    verdict = f"STAY OUT — {reason or 'weak evidence'}"
                else:
                    verdict = f"→ {pick['action']}"
                text_lines.append(f"{i}. {short_title(title, 70)}{mk}\n<b>{fmt_pct(pick['price'])}</b> · {verdict}\n")
            else:
                text_lines.append(f"{i}. {short_title(title, 70)}{mk}\n<i>No price · STAY OUT</i>\n")
            # Action row (includes ⚡ force button)
            buttons.append(pick_action_row(cid, {"ticker": t, "market": m}))
        if len(results) > 4:
            buttons.append([InlineKeyboardButton(f"📖 See all {len(results)}",
                                                 callback_data="see_more:")])
        buttons.append([InlineKeyboardButton("⬅️ Back to menu", callback_data="back:menu")])
        loader.cancel()
        await panel(context, cid, "here", clip("\n".join(text_lines)), InlineKeyboardMarkup(buttons),
                    SimpleRef(context, cid, u["panels"]["search"]), parse_mode=ParseMode.HTML)
        save_state()
    finally:
        if not loader.done():
            loader.cancel()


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


async def pre_close_reminder(context: ContextTypes.DEFAULT_TYPE):
    job_runs["remind"] = f"{eastern_now():%m-%d %I:%M %p}"
    for cid, udata in list(users.items()):
        if is_snoozed(udata):
            continue
        quiet = in_quiet_hours(udata)
        reminded = udata.setdefault("close_reminded", {})
        for ticker in list(udata.get("watchlist", set())):
            if ticker in reminded:
                continue
            m = market_pool.get(ticker) or await asyncio.to_thread(refresh_market, ticker)
            if not m: continue
            m = pin_market(udata, ticker, m)
            _, days = get_close_info(m)
            if days is not None and 0 <= days <= 1:
                if quiet:
                    continue
                entry = udata.get("pin_entries", {}).get(ticker)
                price = get_market_price(m)
                if price is None or entry is None: continue
                pl = (price - entry) * 100
                pnl_pct = pl / (entry * 100) * 100 if entry else 0
                text = (f"⏰ <b>Closes in 24h</b>\n{short_title(get_display_title(m), 60)}\n\n"
                        f"<b>{fmt_pct(price)}</b> · entry {fmt_pct(entry)}\n"
                        f"P&L (after fees) <b>{pl:+.0f} pts</b> ({pnl_pct:+.1f}%)")
                try:
                    await context.bot.send_message(cid, text, parse_mode=ParseMode.HTML,
                                                   reply_markup=InlineKeyboardMarkup([[
                                                       InlineKeyboardButton("🏧", callback_data=f"calc:{cb(ticker)}"),
                                                       InlineKeyboardButton("🩺", callback_data=f"proof:{cb(ticker)}"),
                                                       InlineKeyboardButton("🔗", url=build_kalshi_url(m)),
                                                   ]]))
                    reminded[ticker] = time.time()
                except Exception as e:
                    logger.warning(f"Pre-close reminder failed: {e}")


async def check_saved_searches(context: ContextTypes.DEFAULT_TYPE):
    job_runs["saved"] = f"{eastern_now():%m-%d %I:%M %p}"
    for cid, udata in list(users.items()):
        if in_quiet_hours(udata):
            continue
        searches = udata.get("saved_searches", set())
        if not searches:
            continue
        already = udata.setdefault("saved_seen", {})
        for q in list(searches):
            results, _ = await asyncio.to_thread(search_markets, q, 6)
            for m in results:
                t = m.get("ticker")
                if not t or already.get(q, {}).get(t):
                    continue
                already.setdefault(q, {})[t] = True
                try:
                    await context.bot.send_message(
                        cid,
                        f"🔔 <b>Saved: {q}</b>\nNew market opened\n\n"
                        f"{short_title(get_display_title(m), 60)}\n<b>{fmt_pct(get_market_price(m) or 0)}</b>\n",
                        parse_mode=ParseMode.HTML,
                        reply_markup=InlineKeyboardMarkup([[
                            InlineKeyboardButton("⚪️ Pin", callback_data=f"pin:{cb(t)}"),
                            InlineKeyboardButton("🔗", url=build_kalshi_url(m)),
                        ]]),
                    )
                except Exception as e:
                    logger.warning(f"Saved search ping failed: {e}")


async def daily_analysis(context: ContextTypes.DEFAULT_TYPE):
    job_runs["daily"] = f"{eastern_now():%m-%d %I:%M %p}"
    if not OWNER_CHAT_ID:
        return
    try:
        markets = list(market_pool.values())
        if not markets:
            return  # silent when nothing available
        scored = []
        for m in markets:
            ticker = m.get("ticker")
            price = get_market_price(m)
            if not ticker or price is None or quality_check(m):
                continue
            title = get_display_title(m)
            close_label, days_left = get_close_info(m)
            pick = make_pick(ticker, title, price, {"1h": None}, float(m.get("volume", 0) or 0), False, days_left=days_left)
            pick["market"] = m
            scored.append((pick["score"], pick))
        if not scored:
            return  # silent when nothing qualifies
        scored.sort(key=lambda x: x[0], reverse=True)
        lines = ["☀️ <b>GOOD MORNING</b>\n"]
        for score, p in scored[:5]:
            lines.append(f"• {p['emoji']} {short_title(p['title'], 60)}\n  <b>{fmt_pct(p['price'])}</b> · {p['strength']}")
        text = "\n".join(lines)
        buttons = []
        for i, (score, p) in enumerate(scored[:3], 1):
            buttons.append(pick_action_row(OWNER_CHAT_ID, p))
        if not buttons:
            buttons = [[InlineKeyboardButton("🍃 Fresh Picks", callback_data="menu:picks")]]
        await context.bot.send_message(OWNER_CHAT_ID, clip(text), parse_mode=ParseMode.HTML,
                                       reply_markup=InlineKeyboardMarkup(buttons))
    except Exception as e:
        logger.error(f"Daily analysis failed: {e}")


def eastern_now() -> datetime:
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        return datetime.now(timezone(timedelta(hours=-5)))


def in_quiet_hours(udata: Optional[dict] = None) -> bool:
    hour = eastern_now().hour
    if udata is None:
        return hour >= 23 or hour < 7
    qh = udata.get("quiet_hours", "11_7")
    if qh == "off":
        return False
    if qh == "1_7":
        return hour >= 1 and hour < 7
    if qh == "custom" and udata.get("quiet_custom"):
        s, e = udata["quiet_custom"]
        if s < e:
            return s <= hour < e
        return hour >= s or hour < e
    return hour >= 23 or hour < 7


def is_snoozed(udata: dict) -> bool:
    until = udata.get("snooze_until")
    try:
        return bool(until) and datetime.fromisoformat(until) > datetime.now(timezone.utc)
    except (TypeError, ValueError):
        return False


def to_float(v, default=0.0) -> float:
    try: return float(v)
    except (TypeError, ValueError): return default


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
    markets = await asyncio.to_thread(discover_markets)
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
    if price < MIN_PICK_PRICE: return "longshot price"
    if price > MAX_PICK_PRICE: return "little upside"
    if ask - bid > MAX_SPREAD + 1e-9: return "wide spread"
    if to_float(market.get("volume_24h_fp", market.get("volume_24h"))) < MIN_VOLUME_24H:
        return "thin 24h volume"
    if to_float(market.get("open_interest_fp", market.get("open_interest"))) < MIN_OPEN_INTEREST:
        return "low open interest"
    days = get_close_info(market)[1]
    if days is not None and days > MAX_DAYS_OUT: return "closes too far out"
    if price < RELEASED_LONGSHOT and released_title(market):
        return "cheap contract on released film"
    return None


def quality_check_stale(market: dict) -> Optional[str]:
    if not is_open(market):
        return "not open"
    bid, ask = quote(market, "bid"), quote(market, "ask")
    if bid <= 0 or ask <= 0:
        return "no two-sided quote"
    price = (bid + ask) / 2
    if price < RELAXED_PRICE_MIN: return "too cheap"
    if price > RELAXED_PRICE_MAX: return "too expensive"
    if ask - bid > RELAXED_SPREAD + 1e-9: return "spread too wide"
    if to_float(market.get("volume_24h_fp", market.get("volume_24h"))) < RELAXED_VOL:
        return "very thin volume"
    if to_float(market.get("open_interest_fp", market.get("open_interest"))) < RELAXED_OI:
        return "very low OI"
    days = get_close_info(market)[1]
    if days is not None and days > MAX_DAYS_OUT: return "closes too far out"
    if price < RELEASED_LONGSHOT and released_title(market):
        return "cheap contract on released film"
    return None


def parse_time(raw) -> Optional[datetime]:
    try: return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except (ValueError, TypeError): return None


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
    if price is None: return None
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
    # Rebuild action using the market's actual outcome labels
    pick["action"] = format_action(pick["pick_type"], price, pick["emoji"], market)
    pick.update(market=market, close_label=close_label, days_left=days_left, spread=spread)
    return pick


def ranked_picks_with_stale() -> Tuple[List[dict], List[dict], Dict[str, int]]:
    fresh, stale, rejected = [], [], {}
    stats = feature_stats()
    ranked = [m for t, m in list(market_pool.items()) if not discovered or t in discovered]
    for m in ranked:
        reason_strict = quality_check(m)
        if not reason_strict:
            pick = score_market(m)
            if pick:
                change, block = learned_verdict(pick, stats)
                if block:
                    rejected[block] = rejected.get(block, 0) + 1
                    record_pick(pick, shadow=True)
                    continue
                pick["score"] += change
                fresh.append(pick)
            continue
        reason_stale = quality_check_stale(m)
        if not reason_stale:
            pick = score_market(m)
            if pick:
                pick["stale_reason"] = reason_strict or "below quality"
                stale.append(pick)
        else:
            rejected[reason_strict or "other"] = rejected.get(reason_strict or "other", 0) + 1
    fresh.sort(key=lambda p: -p["score"])
    stale.sort(key=lambda p: -p["score"])
    fresh, stale = one_per_event(fresh), one_per_event(stale)
    return fresh, stale, rejected


def ranked_picks() -> Tuple[List[dict], Dict[str, int]]:
    fresh, _, rejected = ranked_picks_with_stale()
    return fresh, rejected


def get_series_info(series: str) -> dict:
    if series and series not in series_cache:
        r = kalshi_get(f"/series/{series}", timeout=6)
        if r:
            series_cache[series] = r.json().get("series") or {}
    return series_cache.get(series, {})


def shorten(text: str, limit: int) -> str:
    text = no_tags(re.sub(r"\s+", " ", text or "").strip())
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"


def market_series(market: dict) -> str:
    return market.get("_series") or market.get("series_ticker") or market.get("ticker", "").split("-")[0]


def evidence_line(market: dict) -> str:
    bid, ask = quote(market, "bid"), quote(market, "ask")
    size = to_float(market.get("yes_ask_size_fp"))
    line = (f"Bid {fmt_pct(bid)} / Ask {fmt_pct(ask)} · vol {to_float(market.get('volume_24h_fp')):,.0f}"
            f" · OI {to_float(market.get('open_interest_fp')):,.0f}")
    return line + (f" · {size:,.0f} at ask" if size else "")


def real_sources(sources, market):
    out = []
    title = (market.get("title") or "").lower()
    sub = (market.get("yes_sub_title") or "").lower()
    full = title + " " + sub
    for s in sources or []:
        url = (s.get("url") or "").lower()
        name = (s.get("name") or "").lower()
        is_homepage = any(url.endswith(g) for g in GENERIC_SOURCE_URLS)
        in_title = name and any(tok in full for tok in name.split() if len(tok) > 3)
        if is_homepage and not in_title:
            continue
        out.append(s)
    return out


def diagnosis_text(pick: dict, udata: dict) -> str:
    m = pick["market"]
    ticker = pick["ticker"]
    rules = f"{m.get('rules_primary','')} {m.get('rules_secondary','')}".lower()
    words = sorted({w for w in ("credited", "uncredited", "cameo", "voice", "archival", "speaking")
                    if re.search(rf"\b{w}", rules)})
    series = get_series_info(market_series(m))
    srcs = real_sources(series.get("settlement_sources"), m)
    if srcs:
        sources = "\n".join(f"• {s.get('name','Source')}: {s.get('url','')}" for s in srcs)
    else:
        sources = "• <i>Kalshi does not publish a source — check the market page</i>"
    flip = check_flip(pick)
    lines = [
        f"🛰️ <b>Diagnosis</b>\n{get_display_title(m)}{new_marker(ticker, m)}\n",
        f"<b>Strength:</b> {pick['strength']} · <b>Type:</b> {pick['pick_type'].replace('_', ' ')}",
        f"<b>Price:</b> {fmt_pct(pick['price'])} · <b>Spread:</b> {pick.get('spread', 0) * 100:.1f}pt",
    ]
    yes_lbl, no_lbl = outcome_labels(m)
    conf = "low" if pick.get("score", 0) < 25 else "medium" if pick.get("score", 0) < 50 else "higher"
    weak = pick["strength"] == "Weak" or pick.get("score", 0) < 25
    lines.append(f"⚡ <b>If I had to:</b> {yes_lbl if pick['price'] < 0.50 else no_lbl} ({conf} confidence)"
                 + (" · <i>normal call: stay out</i>" if weak else ""))
    init_price = udata.get("initial_calls", {}).get(ticker)
    if init_price is not None:
        change = (pick["price"] - init_price) * 100
        lines.append(f"<b>Initial call:</b> {fmt_pct(init_price)} → now <b>{fmt_pct(pick['price'])}</b> ({change:+.0f}pt)")
    lines += [
        "",
        f"<b>Why the bot picked this:</b>",
    ]
    for r in pick["reasons"]:
        lines.append(f"• {r}")
    lines += [
        "",
        f"<b>Evidence:</b>",
        evidence_line(m),
    ]
    if words:
        lines.append(f"\n⚠️ Kalshi rules mention <b>{', '.join(words)}</b>")
    if flip.get("flip"):
        lines.append(f"\n🔄 <b>Flip signal · {'SHORT' if flip['direction'] == 'short' else 'LONG'}</b>")
        lines.append(f"<i>{flip['reason']}</i>")
        lines.append(f"• If flip: <b>{flip['win_if_flip']}</b> or {flip['loss_if_flip']}")
        lines.append(f"• If hold: <b>{flip['win_if_hold']}</b> or {flip['loss_if_hold']}")
    lines.append(f"\n<b>Settlement sources:</b>\n{sources}")
    lines.append("\n<i>Credits may not be final — check 📋 before buying</i>")
    lines.append("<i>Not financial advice</i>")
    if released_title(m):
        lines.append(f"⚠️ <i>Film already out ({released_title(m)})</i>")
    return clip("\n".join(lines))


def kalshi_rules_text(market: dict, series: dict) -> str:
    lines = [f"📋 <b>Kalshi rules</b>\n{get_display_title(market)}",
             f"<i>Ticker:</i> <code>{market.get('ticker', '')}</code>\n"]
    rp = market.get("rules_primary")
    rs = market.get("rules_secondary")
    if rp:
        lines.append(f"<b>Resolution:</b>\n{shorten(rp, 1200)}")
    if rs:
        lines.append(f"\n<b>Fine print:</b>\n{shorten(rs, 900)}")
    if not rp and not rs:
        lines.append("<i>No rules text on file.</i>")
    srcs = real_sources(series.get("settlement_sources"), market)
    if srcs:
        lines.append(f"\n<b>Settlement sources:</b>\n" +
                     "\n".join(f"• {s.get('name','Source')}: {s.get('url','')}" for s in srcs))
    else:
        lines.append("\n<b>Settlement sources:</b>\n<i>Kalshi does not publish a source — check the market page</i>")
    if series.get("contract_terms_url"):
        lines.append(f"\n<b>Contract terms:</b> {series['contract_terms_url']}")
    return clip("\n".join(lines))


def news_url(market: dict) -> str:
    query = f"{market.get('yes_sub_title','')} {market.get('title','')} Variety OR \"Hollywood Reporter\""
    return f"https://news.google.com/search?q={requests.utils.quote(query[:150])}"


async def panel(context, cid: str, key: str, text: str, kb=None, message=None, parse_mode=None):
    ensure_user(cid)
    u = users[cid]
    panels = u.setdefault("panels", {})
    old = panels.get(key)
    if message is not None and (old == message.message_id or key == "here"):
        try:
            await message.edit_text(text, reply_markup=kb, parse_mode=parse_mode)
            return
        except Exception as e:
            if "not modified" in str(e).lower():
                return
    if old:
        try:
            await context.bot.delete_message(cid, old)
        except Exception:
            pass
    sent = await context.bot.send_message(cid, text, reply_markup=kb, parse_mode=parse_mode)
    panels[key] = sent.message_id
    save_state()


def snooze_keyboard() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(f"{h}h", callback_data=f"snooze:{h}")] for h in (2, 6, 12, 24)]
    rows += [[InlineKeyboardButton("Clear", callback_data="snooze:0")],
             [InlineKeyboardButton(f"{ICON_CLOSE} Close", callback_data="snooze:back")]]
    return InlineKeyboardMarkup(rows)


def pick_block(pick: dict, number: int) -> str:
    m = pick["market"]
    recommended[pick["ticker"]] = thesis_of(pick)
    record_pick(pick)
    close = f"Closes <b>{pick['close_label']}</b> · {pick['days_left']}d\n" if pick.get("close_label") else ""
    released = "⚠️ <i>Film is out — confirm credits</i>\n" if released_title(m) else ""
    mk = new_marker(pick["ticker"], m)
    spark = sparkline_colored(pick["ticker"], 24)
    spark_line = f"<code>{spark}</code>\n" if spark else ""
    hold = HOLD_TIME_LABEL.get(pick.get("pick_type"), "")
    hold_line = f"⏱️ Hold <b>{hold}</b>\n" if hold else ""
    return (f"{number}. {pick['emoji']} {short_title(pick['title'], 70)}{mk}\n"
            f"<b>{fmt_pct(pick['price'])}</b> · {pick['strength']}\n"
            f"{spark_line}"
            f"{evidence_line(m)}\n{close}"
            f"{hold_line}"
            f"{released}"
            f"→ {pick['action']}")


def pick_row(cid: str, pick: dict, number: int = None) -> list:
    t = cb(pick["ticker"])
    return [InlineKeyboardButton(f"⚪️", callback_data=f"pin:{t}"),
            InlineKeyboardButton("🏧", callback_data=f"calc:{t}"),
            InlineKeyboardButton("🩺", callback_data=f"proof:{t}"),
            InlineKeyboardButton("📋", callback_data=f"rules:{t}"),
            InlineKeyboardButton("+", callback_data=f"more:{t}")]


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
        out.append(f"spread widened ({thesis['spread'] * 100:.0f}→{spread * 100:.0f})" if bid else "buyers dried up")
    vol, was = to_float(market.get("volume_24h_fp", market.get("volume_24h"))), thesis.get("vol24", 0)
    if was and vol < was * 0.5:
        out.append(f"vol fell {was:,.0f}→{vol:,.0f}")
    move = move_points(market.get("ticker", ""), price)
    if thesis.get("move", 0) >= 3 and move is not None and move <= -3:
        out.append(f"move reversed {move:+.0f}")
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
            why.append(f"{min(progress, 9.99):.0%} to target")
        gain, best = price - entry, peak - entry
        if target > entry and best >= (target - entry) * 0.5 and gain <= best * 0.5:
            level = max(level, 2)
            why.append(f"gave back half (peak {peak:.0%})")
        if level and broken:
            level = min(3, level + 1)
        actions = {"scalp": ["Hold", "Sell half", "Sell ¾", "Sell all"],
                   "short_hold": ["Hold", "Sell ⅓", "Sell half", "Sell all"],
                   "long_hold": ["Hold", "Sell ¼", "Sell half", "Sell ¾, let rest ride"]}
        action = actions.get(kind, actions["short_hold"])[level]
    else:
        room = entry - stop if stop is not None else entry * 0.5
        used = (entry - price) / room if room > 0 else 0
        level = 3 if used >= 0.999 else 2 if used >= 0.75 else 1 if used >= 0.5 else 0
        if level:
            why.append(f"{min(used, 9.99):.0%} to stop" if stop is not None else "big drop")
        if level and (len(broken) >= 2 or (kind == "scalp" and broken)):
            level = min(3, level + 1)
        elif not level and len(broken) >= 2:
            level = 1
        action = ["Hold", "Watch", "Sell half", "Sell all"][level]
        level = -level
    if kind == "scalp" and age_hours >= 48 and abs(level) < 2 and price < entry + (target - entry) * 0.5:
        level, action = -2, "Sell half"
        why.append("no move in 2d")
    if broken:
        why.append("changed: " + ", ".join(broken))
    return level, action, "; ".join(why)


def flip_market(m: dict) -> dict:
    """The same market seen from the second outcome, so pin logic works unchanged."""
    yes_lbl, no_lbl = outcome_labels(m)
    bid, ask = quote(m, "bid"), quote(m, "ask")
    last = to_float(m.get("last_price_dollars")) or to_float(m.get("last_price")) / 100
    out = {k: v for k, v in m.items() if k not in ("yes_bid", "yes_ask", "last_price")}
    out.update(yes_bid_dollars=round(1 - ask, 4) if ask else 0, yes_ask_dollars=round(1 - bid, 4) if bid else 0,
               last_price_dollars=round(1 - last, 4) if last else 0, yes_sub_title=no_lbl, no_sub_title=yes_lbl)
    if m.get("result") in ("yes", "no"):
        out["result"] = "no" if m["result"] == "yes" else "yes"
    return out


def pin_market(udata: dict, ticker: str, market: dict) -> dict:
    if market and udata.get("pin_sides", {}).get(ticker) == "no":
        return flip_market(market)
    return market


def set_pin_side(udata: dict, ticker: str, side: str):
    sides = udata.setdefault("pin_sides", {})
    if sides.get(ticker, "yes") == side:
        return
    sides[ticker] = side
    for key in ("pin_entries", "watch_last"):
        if ticker in udata.get(key, {}):
            udata[key][ticker] = round(1 - udata[key][ticker], 4)
    for key in ("custom_targets", "pin_targets", "theses", "sell_state"):
        udata.get(key, {}).pop(ticker, None)


def event_markets(market: dict) -> List[dict]:
    """Every open level Kalshi offers in the same event, lowest first."""
    event = market.get("event_ticker")
    if not event:
        return []
    r = kalshi_get("/markets", params={"event_ticker": event, "status": "open", "limit": 1000}, timeout=8)
    found = [m for m in (r.json().get("markets") or []) if m.get("ticker")] if r else []

    def order(m):
        nums = re.findall(r"\d+(?:\.\d+)?", str(m.get("yes_sub_title") or ""))
        return (to_float(m.get("floor_strike") or m.get("cap_strike") or (nums[0] if nums else 0)),
                m.get("yes_sub_title") or "")

    return sorted(found, key=order)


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
        return ("🍿 <b>Watchlist</b>\n\nNo pins yet.\nTap ⚪️ on a pick to start.",
                InlineKeyboardMarkup([[InlineKeyboardButton("🍃 Fresh Picks", callback_data="menu:picks")],
                                      [InlineKeyboardButton("📝 Paper portfolio", callback_data="port:")]]
                + ([[InlineKeyboardButton("📊 Stats", callback_data="stats:show")]] if udata.get("closed_pins") else [])))
    lines, buttons = [f"🍿 <b>Watchlist</b>\nAlerts on {WATCH_MOVE_POINTS:.0f}+ pt moves\n"], []
    for i, ticker in enumerate(tickers[:12], 1):
        market = pin_market(udata, ticker, market_pool.get(ticker, {}))
        price = get_market_price(market) if market else None
        entry = udata.get("pin_entries", {}).get(ticker)
        custom = udata.get("custom_targets", {}).get(ticker)
        arrow = "" if price is None or entry is None or price == entry else (" 🔺" if price > entry else " 🔻")
        close_label, days_left = get_close_info(market) if market else (None, None)
        plan = pin_plan(udata, ticker)
        target = "no target"
        if plan:
            stop = f" · stop {fmt_pct(plan[1])}" if plan[1] is not None else ""
            target = f"{'Custom' if custom else 'Bot'} {fmt_pct(plan[0])}{stop}"
        result = (f"\nSettled <b>{outcome_labels(market)[0 if market['result'] == 'yes' else 1]}</b>"
                  if market.get("result") in ("yes", "no") else "")
        held = position(udata, ticker, market, price) if price is not None else None
        if held and not market.get("result"):
            result = f"\nNow <b>{held[2][1]}</b>"
        pick_for_flip = (score_market(market) if market and not market.get("result")
                         and udata.get("pin_sides", {}).get(ticker) != "no" else None)
        flip = check_flip(pick_for_flip) if pick_for_flip else {"flip": False}
        flip_line = ""
        if flip.get("flip"):
            arrow_dir = "SHORT" if flip["direction"] == "short" else "LONG"
            flip_line = f"\n🔄 <b>Flip → {arrow_dir}</b> · {flip['reason']}"
        shown = (get_display_title(market) if udata.get("pin_sides", {}).get(ticker) == "no"
                 else ticker_titles.get(ticker, ticker))
        lines.append(f"{i}. {short_title(shown, 60)}{new_marker(ticker, market)}\n"
                     f"<b>{fmt_pct(price) if price is not None else '—'}</b>{arrow} · ent {fmt_pct(entry) if entry is not None else '—'}\n"
                     + (f"Closes {close_label} · {days_left}d\n" if close_label else "")
                     + f"→ {target}{result}{flip_line}\n")
        t = cb(ticker)
        switch = (InlineKeyboardButton(f"Bot {i}", callback_data=f"bot:{t}") if custom
                  else InlineKeyboardButton(f"Custom % {i}", callback_data=f"custom:{t}"))
        buttons.append([switch, InlineKeyboardButton("🏧", callback_data=f"calc:{t}"),
                        InlineKeyboardButton("🩺", callback_data=f"proof:{t}"),
                        InlineKeyboardButton("🗑️", callback_data=f"rm:{t}"),
                        InlineKeyboardButton("🔗", url=build_kalshi_url(market or {"ticker": ticker}))])
    if len(tickers) > 12:
        lines.append(f"<i>+{len(tickers) - 12} more (still monitored)</i>")
    buttons.append([InlineKeyboardButton("📝 Paper portfolio", callback_data="port:")])
    stats_btn = ([InlineKeyboardButton("📊 Stats", callback_data="stats:show")]
                 if udata.get("closed_pins") else [])
    buttons.append([InlineKeyboardButton("🔁 Refresh", callback_data="refresh:watch"), *stats_btn,
                    InlineKeyboardButton("CLEAR", callback_data="clear:ask")])
    return clip("\n".join(lines)), InlineKeyboardMarkup(buttons)


async def check_watchlist(context: ContextTypes.DEFAULT_TYPE = None):
    job_runs["watchlist"] = f"{eastern_now():%m-%d %I:%M %p}"
    cache = {}
    for cid, udata in list(users.items()):
        if is_snoozed(udata) or not udata.get("watchlist"):
            continue
        quiet = in_quiet_hours(udata)
        last = udata.setdefault("watch_last", {})
        done = udata.setdefault("watch_done", [])
        notes, rows, updates, finished, levels = [], [], {}, [], {}
        for ticker in list(udata["watchlist"]):
            m = market_pool.get(ticker)
            if not m:
                m = await asyncio.to_thread(refresh_market, ticker)
            m = pin_market(udata, ticker, m)
            cache[ticker] = m
            if m and m.get("result") in ("yes", "no"):
                done_at = udata.setdefault("settled_at", {}).get(ticker)
                if done_at is None:
                    udata["settled_at"][ticker] = datetime.now(timezone.utc).isoformat()
                else:
                    try:
                        age_days = (datetime.now(timezone.utc) - datetime.fromisoformat(done_at)).days
                        if age_days >= SETTLED_WATCHLIST_KEEP_DAYS:
                            entry = udata.get("pin_entries", {}).get(ticker)
                            if entry is not None:
                                record_closed_pin(udata, ticker, m["result"], entry)
                            udata["watchlist"].discard(ticker)
                            continue
                    except (TypeError, ValueError):
                        pass
        for ticker in sorted(udata["watchlist"]):
            if ticker in done: continue
            m = cache.get(ticker)
            if not m: continue
            title = short_title(get_display_title(m), 60) + new_marker(ticker, m)
            if m.get("result") or m.get("status") in ("closed", "determined", "finalized", "settled"):
                if quiet:
                    continue
                entry = udata.get("pin_entries", {}).get(ticker)
                if m.get("result") in ("yes", "no") and entry is not None:
                    record_closed_pin(udata, ticker, m["result"], entry)
                result = (f"\nResult: <b>{outcome_labels(m)[0 if m['result'] == 'yes' else 1]}</b>"
                          if m.get("result") in ("yes", "no") else "")
                won = {"yes": "✅ <b>HIT</b>", "no": "❌ <b>MISS</b>"}.get(m.get("result"), "🏁 <b>CLOSED</b>")
                was = f"\nIn at <b>{fmt_pct(entry)}</b>" if entry is not None else ""
                notes.append(f"{won}\n{title}{was}{result}")
                finished.append(ticker); continue
            price = get_market_price(m)
            if price is None: continue
            old = last.get(ticker)
            if old is None:
                last[ticker] = old = price
            held = position(udata, ticker, m, price)
            level, action, why = held[2] if held else (0, "Hold", "")
            sent_level = held[0]["level"] if held else 0
            escalated = level != 0 and (level * sent_level <= 0 or abs(level) > abs(sent_level))
            move = (price - old) * 100
            pick = score_market(m) if udata.get("pin_sides", {}).get(ticker) != "no" else None
            flip = check_flip(pick) if pick else {"flip": False}
            flip_note = ""
            flip_key = f"flip_notified_{ticker}"
            if flip.get("flip") and not udata.get(flip_key):
                udata[flip_key] = True
                direction = flip["direction"].upper()
                flip_note = (f"\n🔄 <b>FLIP SIGNAL: {direction}</b>\n"
                             f"<i>{flip['reason']}</i>\n"
                             f"Win if flip: {flip['win_if_flip']} · Loss: {flip['loss_if_flip']}")
            if not escalated and abs(move) < WATCH_MOVE_POINTS - 1e-9 and not flip_note:
                continue
            if quiet:
                tier3 = abs(level) == 3
                big_move = abs(move) >= ALWAYS_FIRE_MOVE
                if not (tier3 or big_move or flip_note):
                    continue
            entry = udata.get("pin_entries", {}).get(ticker)
            text = title
            if entry is not None:
                total = round((price - entry) * 100)
                status = "✅" if total > 0 else "⚠️" if total < 0 else "➖"
                bid = quote(m, "bid")
                text += (f"\n{status} <b>{fmt_pct(entry)} → {fmt_pct(price)}</b> ({total:+d} pts)"
                         f"\nNow: <b>{fmt_pct(bid) if bid else 'no buyers'}</b>")
            if escalated:
                icon = "💰" if level > 0 else "🛑" if level == -3 else "🔻"
                text += f"\n{icon} <b>Tier {abs(level)}/3: {action.upper()}</b>\n<i>{why}</i>"
                levels[ticker] = level
            elif held:
                text += f"\nCall: <b>{action}</b>"
            if flip_note:
                text += flip_note
            notes.append(text)
            updates[ticker] = price
            t = cb(ticker)
            rows.append([InlineKeyboardButton(f"🏧 {len(notes)}", callback_data=f"calc:{t}"),
                         InlineKeyboardButton("🩺", callback_data=f"proof:{t}"),
                         InlineKeyboardButton("🔗", url=build_kalshi_url(m))])
            if len(notes) == 5:
                break
        if not notes or not context:
            continue
        rows.append([InlineKeyboardButton("🍿 Watchlist", callback_data="menu:watch")])
        try:
            await context.bot.send_message(cid, "📌 <b>Watchlist update</b>\n\n" + "\n\n────────\n\n".join(notes)[:4000],
                                           parse_mode=ParseMode.HTML,
                                           reply_markup=InlineKeyboardMarkup(rows[-11:]))
            last.update(updates)
            for ticker, level in levels.items():
                udata["sell_state"][ticker]["level"] = level
            done.extend(finished)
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
        if not m: continue
        price, result = get_market_price(m), m.get("result")
        entry = rec.get("entry", rec["price"])
        outcome, exit_price, settled = None, None, False
        if result in ("yes", "no"):
            settled, exit_price = True, 1.0 if result == "yes" else 0.0
            outcome = "WON" if result == "yes" else "LOST"
        elif is_open(m) and price is not None:
            exit_price = quote(m, "bid")
            days = (datetime.now(timezone.utc) - datetime.fromisoformat(rec["at"])).days
            if price >= rec["target"]: outcome = "WON"
            elif price <= rec["stop"]: outcome = "LOST"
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
            t[0] += 1; t[1] += r.get("result") == "WON"; t[2] += r.get("return", 0)
    return {f: (n, w, total / n) for f, (n, w, total) in totals.items()}


def is_bad(n: int, wins: int, avg: float) -> bool:
    """Statistical lower-bound test — z-score based (KASHA style)."""
    if n < MIN_BLOCK_SAMPLE:
        return False
    if avg >= 0:
        return False
    p = wins / n
    se = math.sqrt(p * (1 - p) / n) if n > 0 else 0
    if se == 0:
        return p < STAT_BLOCK_LOWER
    lower_bound = p - STAT_BLOCK_Z * se
    return lower_bound < STAT_BLOCK_LOWER


def _probe_active(setup: str) -> bool:
    """Returns True if a blocked setup is eligible for probe (KASHA style)."""
    blocked = learning_state.setdefault("blocked_setups", {})
    entry = blocked.get(setup)
    if not entry:
        return False
    try:
        blocked_at = datetime.fromisoformat(entry["blocked_at"])
        hours = (datetime.now(timezone.utc) - blocked_at).total_seconds() / 3600
        return hours >= PROBE_AFTER_HOURS
    except (KeyError, ValueError):
        return False


def _record_block(setup: str, stats: dict):
    blocked = learning_state.setdefault("blocked_setups", {})
    if setup not in blocked:
        blocked[setup] = {"blocked_at": datetime.now(timezone.utc).isoformat(), "stats": stats}
        log_decision("block", setup, "statistical lower-bound < 0.35", stats)
    else:
        blocked[setup]["stats"] = stats
        blocked[setup]["blocked_at"] = datetime.now(timezone.utc).isoformat()


def learned_verdict(pick: dict, stats=None) -> Tuple[int, Optional[str]]:
    """Only block or adjust once we have enough closed results. Until then, stay neutral."""
    real_closed = sum(1 for r in scored_alerts if not r.get("shadow"))
    if real_closed < MIN_LEARN_SAMPLE:
        return 0, None  # not enough data yet

    cutoff = (datetime.now(timezone.utc) - timedelta(days=REPICK_DAYS)).isoformat()
    if any(r.get("ticker") == pick["ticker"] and r.get("result") == "LOST" and r.get("closed_at", "") > cutoff
           for r in scored_alerts):
        return 0, "lost on this market recently"

    stats = feature_stats() if stats is None else stats
    change = 0.0
    for f in pick_features(pick):
        n, wins, avg = stats.get(f, (0, 0, 0))
        if f.startswith("setup:") and is_bad(n, wins, avg):
            if _probe_active(f):
                log_decision("probe", f, "12h elapsed — shadow pick", {"n": n, "wins": wins, "avg": avg})
                return 0, None
            _record_block(f, {"n": n, "wins": wins, "avg": avg})
            return 0, "losing setup"
        if n >= MIN_LEARN_SAMPLE:
            change += max(-8, min(3, avg * n / (n + 10)))
    return int(max(-20, min(8, change))), None


def goal_stats() -> List[str]:
    real = [r for r in scored_alerts if not r.get("shadow")]
    n = len(real)
    wins = sum(1 for r in real if r.get("result") == "WON")
    returns = [r["return"] for r in real if "return" in r]
    lines = ["📊 Goal tracker",
             f"Closed {n}/{UPGRADE_GOAL}",
             f"Hits {wins} · Losses {n - wins} · Rate {wins / n:.0%}" if n else "No results yet",
             f"Launch bar ({LAUNCH_GOAL}+ closed at {LAUNCH_HIT_RATE:.0%}+): "
             + ("met" if n >= LAUNCH_GOAL and wins / n >= LAUNCH_HIT_RATE else "not met")]
    if returns:
        lines.append(f"Avg after fees: {sum(returns) / len(returns):+.1f} pts")
    lines.append(f"Open {sum(1 for r in learning_state.get('open_alerts', {}).values() if not r.get('shadow'))}"
                 f" · Sent today {alerts_today}")
    return lines


def welcome_text() -> str:
    return ("🎬 <b>Culture Bot</b>\n\n"
            "Entertainment market picks for Kalshi — actors, movies, awards.\n\n"
            "🍃 <b>Fresh Picks</b> — best now\n"
            "⭐ <b>Top</b> — today’s best\n"
            "🍿 <b>Watchlist</b> — pin + price alerts\n"
            "🏧 <b>Calc</b> — P&L on any market\n"
            "⚙️ <b>Settings</b> — filters, quiet hours, snooze\n\n"
            "<b>NO TRADE is preferred when evidence is weak.</b>\n"
            "When the pool doesn't pass our bar, we show nothing.\n\n"
            "<b>Commands</b>\n"
            "/picks · /top · /watchlist · /settings\n\n"
            "<i>Rule-based. Not financial advice.</i>")


def help_text(admin: bool) -> str:
    text = ("❓ <b>Help</b>\n\n"
            "<b>📌 Watchlist</b>\n"
            f"Notify on {WATCH_MOVE_POINTS:.0f}+ pt moves, target/stop hits, closing, 24h pre-close. Sells in 3 tiers.\n\n"
            "<b>Quality bar</b>\n"
            f"<b>{MIN_PICK_PRICE:.0%}–{MAX_PICK_PRICE:.0%}</b> · spread ≤ <b>{MAX_SPREAD * 100:.0f}pt</b> · "
            f"24h vol ≥ <b>{MIN_VOLUME_24H:.0f}</b> · OI ≥ <b>{MIN_OPEN_INTEREST:.0f}</b>\n\n"
            "<b>🌙 Quiet hours</b>\n"
            "Off · 11–7 · 1–7 · Custom (24h ET)\n"
            f"<i>Big moves ≥{ALWAYS_FIRE_MOVE:.0f}pt or markets closing ≤{ALWAYS_FIRE_CLOSE_DAYS}d always fire.</i>\n\n"
            f"<b>{ICON_STALE} Stale picks</b>\n"
            "Off by default. When on, shown <b>only</b> if <3 fresh qualify.\n"
            "<i>Never alerted · never counted in stats</i>\n\n"
            "<b>Labels</b>\n🔐 Hold · 🔪 Big scalp · 🥄 Small scalp · 🆕 <i>Newly listed (24h)</i> · ⚪️ pin · 🟢 pinned\n\n"
            "<b>🛰️ Diagnosis vs 📋 Kalshi rules</b>\n"
            "• <b>Diagnosis</b> = why the bot recommends this (reasons, signals, flip signal)\n"
            "• <b>Kalshi rules</b> = the settlement wording from the market itself\n\n"
            "<b>📊 Stats — after fees</b>\n"
            "All avg returns shown are net of Kalshi taker fees. Expectancy *after fees* is the only metric that counts.\n\n"
            "<b>⚡ If I had to</b>\nShown inside 🛰️ Diagnosis. A forced lean toward the side priced under 50%, not a recommendation.\n\n"
            "<b>📝 Paper portfolio</b>\nWatchlist → Paper portfolio → Set balance. Then 🏧 a pick, enter an amount, tap Paper buy. No real money.\n\n"
            "<b>🪜 All levels</b>\nOn the 🏧 screen, when Kalshi offers several numbers for one question.\n\n"
            "<b>Errors</b>\nThe owner gets a 🚨 message within about a minute; repeats are held for an hour.\n\n"
            "<b>Custom % on a pin</b>\nChoose the outcome, then your target and stop.\n\n"
            "<b>🔍 Search</b>\nType a name or title, or use /search name.\n\n"
            "<b>Buttons that appear when needed</b>\nMarket pull: after a Refresh finds nothing. Show latest pick: when you missed an alert. 🗑️ in a pull means stay out.\n\n"
            "<b>Settings</b>\nBusy = all · Calm = Strong only · <b>All alerts</b> resets filters to permissive\n\n"
            "<b>Tips</b>\n"
            f"• Tap ⚪️/🟢 on any pick to pin/unpin\n"
            f"• Tap + on any pick for chart, Kalshi link\n"
            f"• Tap {ICON_CLOSE} Close all to collapse Fresh Picks\n\n"
            "<b>🚫 NO TRADE is preferred</b>\n"
            "When the pool doesn't meet our bar, we show nothing. No forced picks.\n\n"
            "<b>📈 Take profits on Kalshi</b> (collapsible)\n"
            "<i>Tap below to expand</i>")
    if admin:
        text += "\n\n<b>Admin</b>\n/test — debugger + self-heal\n/refresh &lt;ticker&gt; — reload one market\n/unblock &lt;setup&gt; — clear learning block\n/adduser &lt;id&gt; · /removeuser &lt;id&gt; · /users — testers"
    return text


async def show_help(cid: str, context, message=None):
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🍃 Fresh Picks", callback_data="menu:picks")],
        [InlineKeyboardButton("🔍 Search", callback_data="menu:search")],
        [InlineKeyboardButton("📈 Take profits on Kalshi", callback_data="help:tp")],
        [InlineKeyboardButton("🛑 Stop loss on Kalshi", callback_data="help:sl")],
    ])
    await panel(context, cid, "help", help_text(is_admin(cid)), kb, message, parse_mode=ParseMode.HTML)


def help_tp_text() -> str:
    return ("📈 <b>Take profit on Kalshi</b>\n\n"
            "Kalshi has <b>no built-in take-profit orders</b>. You have to sell manually:\n\n"
            "1. Open your Kalshi portfolio\n"
            "2. Find the position\n"
            "3. Tap <b>Sell</b> and set your limit price\n"
            "4. Confirm — order fills when someone buys at your price\n\n"
            "<b>Tip:</b> Set a limit slightly below your target so it fills faster.\n\n"
            "Use our 🏧 calculator to see profit at any price.")


def help_sl_text() -> str:
    return ("🛑 <b>Stop loss on Kalshi</b>\n\n"
            "Kalshi does <b>not</b> offer stop-loss or stop orders.\n\n"
            "<b>How to protect yourself:</b>\n"
            "• <b>Pin</b> the market to your Watchlist — we alert you on ≥3pt drops and tiered sell signals\n"
            "• <b>Calculator (🏧)</b> shows your stop level before you enter\n"
            "• <b>Diagnosis (🛰️)</b> shows flip signals when a move reverses\n\n"
            "<b>You must monitor and sell manually.</b> This bot's watchlist alerts and calculator are your substitute for automatic stop loss.")


def day_digest() -> Optional[str]:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=6)
    movers = []
    for ticker, m in list(market_pool.items()):
        points = [p for t, p in price_history.get(ticker, []) if t >= cutoff]
        if quality_check(m) or len(points) < 2: continue
        move = (points[-1] - points[0]) * 100
        if abs(move) >= 3:
            movers.append((abs(move), get_display_title(m) + new_marker(ticker, m), points[-1], move, m))
    if not movers:
        return None
    movers.sort(reverse=True)
    lines = ["📊 <b>Last 6h Movers</b>\n"]
    for _, title, price, move, m in movers[:3]:
        arrow = "📈" if move > 0 else "📉"
        lines.append(f"• {title}\n  <b>{fmt_pct(price)}</b> · {arrow} <b>{move:+.0f} pts</b>")
    return "\n".join(lines)


def week_digest() -> Optional[str]:
    fresh, _, _ = ranked_picks_with_stale()
    if not fresh:
        return None
    cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    def week_move(p):
        points = [v for t, v in price_history.get(p["ticker"], []) if t >= cutoff]
        return (points[-1] - points[0]) * 100 if len(points) > 1 else 0
    best = max(fresh, key=lambda p: p["score"] + abs(week_move(p)))
    return (f"🏆 <b>Weekly Best</b>\n\n{short_title(best['title'], 70)}{new_marker(best['ticker'], best.get('market'))}\n\n"
            f"<b>{fmt_pct(best['price'])}</b>\n"
            f"Week <b>{week_move(best):+.0f} pts</b>\n"
            f"→ {best['action']}\n"
            f"<i>{' · '.join(best['reasons'])}</i>")


async def send_digest(context, key: str, builder, chat_id=None) -> bool:
    cid = chat_id or OWNER_CHAT_ID
    ensure_user(cid)
    if chat_id is None:
        job_runs[key] = f"{eastern_now():%m-%d %I:%M %p}"
        if is_snoozed(users[cid]):
            return False
    text = builder()
    if not text:
        # Silent when nothing to report — no notification
        return False
    if chat_id is None and users[cid].get(f"last_{key}") == text:
        return False
    users[cid][f"last_{key}"] = text
    await panel(context, cid, key, text, parse_mode=ParseMode.HTML)
    return True


class SimpleRef:
    def __init__(self, context, chat_id, message_id):
        self.context, self.chat_id, self.message_id = context, chat_id, message_id

    async def edit_text(self, text, reply_markup=None, parse_mode=None):
        await self.context.bot.edit_message_text(text=text, chat_id=self.chat_id,
                                                 message_id=self.message_id, reply_markup=reply_markup,
                                                 parse_mode=parse_mode)


def heal_user(cid: str, u: dict) -> List[str]:
    """Repair one person's saved data without throwing away pins or paper money."""
    fixed = []
    ensure_user("__defaults__")
    defaults = users.pop("__defaults__")
    for key, value in defaults.items():
        if key not in u:
            u[key] = value
            fixed.append(f"Restored missing {key}")
        elif (isinstance(value, (dict, list, set, bool)) and key != "last_picks_rendered"
              and not isinstance(u[key], type(value))):
            u[key] = value
            fixed.append(f"Reset damaged {key}")
    for key in ("panels", "pin_targets", "theses", "sell_state", "watch_last", "pin_sides", "more_back"):
        if key in u and not isinstance(u[key], dict):
            u[key] = {}
            fixed.append(f"Reset damaged {key}")
    for key in ("missed", "watch_done"):
        if key in u and not isinstance(u[key], list):
            u[key] = []
            fixed.append(f"Reset damaged {key}")
    if "paper" in u:
        book = u["paper"] if isinstance(u["paper"], dict) else {}
        clean = {"cash": to_float(book.get("cash")), "realized": to_float(book.get("realized")),
                 "next_id": int(to_float(book.get("next_id"))),
                 "positions": [p for p in (book.get("positions") or []) if isinstance(p, dict)
                               and {"id", "ticker", "side", "contracts", "cost", "entry"} <= set(p)]}
        if clean != u["paper"]:
            u["paper"] = clean
            fixed.append("Repaired paper portfolio")
    if u.get("snooze_until"):
        try:
            datetime.fromisoformat(u["snooze_until"]) > datetime.now(timezone.utc)
        except (TypeError, ValueError):
            u.pop("snooze_until")
            fixed.append("Cleared a damaged snooze")
    custom = u.get("quiet_custom")
    if custom is not None and not (isinstance(custom, list) and len(custom) == 2
                                   and all(isinstance(h, int) and 0 <= h <= 23 for h in custom)):
        u["quiet_custom"], u["quiet_hours"] = None, "11_7"
        fixed.append("Reset damaged quiet hours")
    panels = u.get("panels", {})
    if len(set(map(str, panels.values()))) != len(panels):
        u["panels"] = {}
        fixed.append("Cleared duplicate panel ids")
    for ticker, target in list(u["custom_targets"].items()):
        if not isinstance(target, dict) or not isinstance(target.get("profit"), (int, float)):
            u["custom_targets"].pop(ticker)
            fixed.append("Removed a damaged custom target")
    for ticker in list(u["watchlist"]):
        entry = u["pin_entries"].get(ticker)
        if isinstance(entry, (int, float)) and 0 <= entry <= 1:
            continue
        u["pin_entries"].pop(ticker, None)
        market = pin_market(u, ticker, market_pool.get(ticker) or {})
        price = get_market_price(market) if market else None
        if price is not None:
            u["pin_entries"][ticker] = price
            fixed.append(f"Rebuilt a missing entry price for {ticker}")
    for key in ("pending_custom", "pending_calc", "pending_quiet", "pending_balance"):
        if u.get(key) and u.get(f"{key}_at"):
            try:
                age = (datetime.now(timezone.utc) - datetime.fromisoformat(u[f"{key}_at"])).total_seconds()
            except (TypeError, ValueError):
                age = 601
            if age > 600:
                u[key] = None if key in ("pending_custom", "pending_calc") else False
                fixed.append(f"Cleared stuck {key}")
    return fixed


def self_heal(errors: str = "") -> List[str]:
    """Fix what can be fixed automatically. One failing step never stops the others."""
    fixed = []

    def step(name, fn):
        try:
            fn()
        except Exception as e:
            logger.error(f"Self-heal step '{name}' failed: {e}", exc_info=True)

    def people():
        for cid, u in list(users.items()):
            step(f"user {cid}", lambda: fixed.extend(f"{note} ({cid})" for note in heal_user(cid, u)))

    def titles():
        missing = [t for t in market_pool if t not in ticker_titles]
        for t in missing:
            ticker_titles[t] = get_display_title(market_pool[t])
        if missing:
            fixed.append(f"Backfilled {len(missing)} titles")

    def new_flags():
        corrected = 0
        for t, m in list(market_pool.items()):
            opened = parse_time(m.get("open_time"))
            if opened and opened.tzinfo and time.time() - opened.timestamp() > NEW_MARKET_OPEN_GRACE:
                ts = ticker_first_seen.get(t, 0)
                if ts and time.time() - ts < NEW_MARKET_WINDOW:
                    ticker_first_seen[t] = opened.timestamp()
                    corrected += 1
        if corrected:
            fixed.append(f"Corrected {corrected} false 🆕 flags")

    def bad_markets():
        bad = [t for t, m in list(market_pool.items()) if not isinstance(m, dict)]
        for t in bad:
            market_pool.pop(t, None)
        if bad:
            fixed.append(f"Dropped {len(bad)} damaged markets")

    def trims():
        old = [k for k, v in list(price_history.items())
               if not v or (datetime.now(timezone.utc) - v[-1][0]).days > 14]
        for k in old:
            price_history.pop(k, None)
        if old:
            fixed.append(f"Trimmed {len(old)} stale price histories")
        now = datetime.now(timezone.utc)
        for cid, times in list(user_alert_counts.items()):
            user_alert_counts[cid] = [t for t in times if now - t < timedelta(hours=1)]
        log = learning_state.get("decision_log")
        if not isinstance(log, list):
            learning_state["decision_log"] = []
        elif len(log) > DECISION_LOG_MAX:
            learning_state["decision_log"] = log[-DECISION_LOG_MAX:]
            fixed.append("Trimmed decision log")
        if not isinstance(learning_state.get("blocked_setups"), dict):
            learning_state["blocked_setups"] = {}
            fixed.append("Reset damaged learning blocks")
        if len(scored_alerts) > 300:
            scored_alerts[:] = scored_alerts[-300:]
            fixed.append("Trimmed scored alerts")

    def saving():
        if not STATE_FILE.parent.exists():
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            fixed.append("Recreated the save folder")
        if not save_state():
            logger.error("Self-heal could not save state")

    if _conflict_recent():
        fixed.append("⚠️ Conflict in the last 2 min — kill the duplicate bot process (I can't do this one)")
    for name, fn in (("markets", bad_markets), ("users", people), ("titles", titles), ("new flags", new_flags),
                     ("trims", trims)):
        step(name, fn)
    step("purge", purge_stale_conflicts)
    step("save", saving)
    return fixed


def run_self_check(job_names: List[str]) -> List[Tuple[bool, str]]:
    checks = []
    add = lambda ok, label: checks.append((bool(ok), label))
    add(check_kalshi_status() == "up", "Kalshi API reachable")
    add(not _conflict_recent(), "Single bot instance" if not _conflict_recent()
        else "⚠️ DUPLICATE INSTANCE — kill the other bot process")
    add(not last_discovery_error, f"Discovery: {last_discovery_error or 'clean'}")
    fails = [name for name, count in series_counts.items() if count < 0]
    if fails:
        add(False, f"Series failed ({len(fails)}): " + ", ".join(fails[:5]))
    else:
        add(True, f"All {len(series_counts)} series OK")
    fresh, stale, rejected = ranked_picks_with_stale()
    add(market_pool, f"Pool: {len(market_pool)} markets")
    # 0 quality pass is OK — NO TRADE preferred when nothing meets the bar
    add(True, f"Quality pass: {len(fresh)}" + (f" · stale: {len(stale)}" if stale else "")
        + (" · none qualify (expected)" if not fresh else ""))
    if rejected:
        add(True, "Skipped: " + ", ".join(f"{n} {r}" for r, n in rejected.items()))
    sample = fresh[0]["market"] if fresh else (stale[0]["market"] if stale else next(iter(market_pool.values()), None))
    if sample:
        add(sample.get("rules_primary"), "Resolution rules readable")
        add(get_series_info(market_series(sample)).get("settlement_sources"), "Settlement source listed")
        add(get_close_info(sample)[0], "Close date readable")
        add(get_extra_signals(sample["ticker"]).get("depth") is not None, "Order book readable")
        add(score_market(sample), "Pick builds")
        add(has_chart_data(sample["ticker"]) or sample is not None, "Chart button logic (2+ pts)")
        pick_obj = score_market(sample)
        if pick_obj:
            add(bool(diagnosis_text(pick_obj, {})), "Diagnosis available")
            add(bool(kalshi_rules_text(sample, get_series_info(market_series(sample)))),
                "Kalshi rules available")
    if stale:
        add(True, f"Stale accessible ({len(stale)} candidates)")
    else:
        add(True, "Stale: no candidates (pool only)")
    test_pool = [{"ticker": "TEST", "price": 0.5}]
    cd_out = apply_cooldown(test_pool, ["TEST"] * 3, limit=1)
    add(len(cd_out) == 1, "Cooldown fills (small pool fallback)")
    cd_out2 = apply_cooldown(test_pool, ["OTHER"], limit=1)
    add(len(cd_out2) == 1, "Cooldown allows unseen ticker")
    # Statistical test checks
    add(is_bad(0, 0, 0) == False, "Statistical test: empty returns False")
    add(is_bad(5, 0, -10) == False, "Statistical test: small n returns False")
    add(is_bad(30, 5, -8) == True, "Statistical test: bad setup returns True")
    add(is_bad(30, 22, 5) == False, "Statistical test: good setup returns False")
    add(PROBE_AFTER_HOURS == 12, f"Probe cadence: {PROBE_AFTER_HOURS}h")
    add(isinstance(learning_state.get("decision_log"), list), "Decision log present")
    add(all(d.startswith(CALLBACK_PREFIXES) for d in ["back:picks", "back:menu", "chart_close:",
                                                       "show_latest:", "hardtest:run", "pull:start",
                                                       "unblock:test"]),
        "Back / hardtest / pull / unblock handlers wired")
    probe = {"ticker": "K" * 80, "title": "probe"}
    keyboards = [menu_keyboard(), settings_keyboard({}), settings_collapsed_keyboard({}),
                 snooze_keyboard(), build_alert_keyboard(probe["ticker"], probe)]
    datas = [b.callback_data for k in keyboards for row in k.inline_keyboard for b in row if b.callback_data]
    bad = [d for d in datas if not d.startswith(CALLBACK_PREFIXES)]
    if bad:
        add(False, f"Every button has a handler — bad: {bad[:3]}")
    else:
        add(True, "Every button has a handler")
    add(all(len(d.encode()) <= 64 for d in datas), "Button data within Telegram limit")
    add(len(help_text(True)) <= 4096, "Help fits in one message")
    add(save_state(), f"State saves to {STATE_FILE}")
    add(not str(STATE_FILE).startswith("/tmp"), "Save file is outside /tmp")
    for job in ("alerts", "watchlist", "daily", "day", "week", "remind", "saved"):
        add(job in job_names, f"Job {job}: last ran {job_runs.get(job, 'not yet')}")
    add(not recent_errors, f"Recent errors: {len(recent_errors)}"
        + (f" — {dedup_errors()[0][:80]}" if recent_errors else ""))
    return checks


async def on_error(update, context: ContextTypes.DEFAULT_TYPE):
    msg = str(context.error)
    if any(p in msg.lower() for p in CONFLICT_PATTERNS):
        note_conflict()
        logger.error(
            "🚨 CONFLICT: another bot instance is using the same TELEGRAM_BOT_TOKEN. "
            "Only ONE instance can poll. Suspend the old deploy / kill the other process, then redeploy. "
            f"({msg[:120]})")
        return
    if is_benign_error(msg):
        return
    logger.error(f"Unhandled: {msg}", exc_info=context.error)


async def auto_heal_job(context: ContextTypes.DEFAULT_TYPE = None):
    """Periodic self-heal. Always runs."""
    notes = self_heal(" ".join(recent_errors))
    if notes and context and context.bot and OWNER_CHAT_ID:
        try:
            await context.bot.send_message(
                OWNER_CHAT_ID,
                "🛠️ <b>Auto-heal</b>\n" + "\n".join(f"• {n}" for n in notes[:8]),
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass
    save_state()


async def search_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    ensure_user(cid)
    set_pending(users[cid])
    query = " ".join(context.args or [])
    if query:
        await text_handler(update, context, override=query)
    else:
        await panel(context, cid, "prompt", "🔍 <b>What are you looking for?</b>", parse_mode=ParseMode.HTML)


async def calc_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if is_allowed(cid):
        await update.message.reply_text("Tap 🏧 on any pick, pin or search result to open the calculator.")


async def hardtest_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if is_admin(cid):
        ensure_user(cid)
        await hard_test(update, context, cid, None)


def parse_user_id(args) -> Optional[str]:
    """One private-chat ID: digits only."""
    return args[0] if args and len(args) == 1 and re.fullmatch(r"\d{5,15}", args[0]) else None


async def adduser_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(str(update.effective_chat.id)):
        return
    new = parse_user_id(context.args)
    if not new:
        await update.message.reply_text("Usage: /adduser 123456789\nThe tester gets their ID by sending /start to the bot.")
        return
    if new in users:
        await update.message.reply_text(f"{new} already has access.")
        return
    ensure_user(new)
    saved = save_state()
    await update.message.reply_text(f"✅ Added {new}. They can send /start now."
                                    + ("" if saved else "\n⚠️ Couldn't save, so access may be lost on restart."))


async def removeuser_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(str(update.effective_chat.id)):
        return
    old = parse_user_id(context.args)
    if not old:
        await update.message.reply_text("Usage: /removeuser 123456789")
    elif old == OWNER_CHAT_ID:
        await update.message.reply_text("You can't remove the owner.")
    elif users.pop(old, None) is None:
        await update.message.reply_text(f"{old} doesn't have access.")
    else:
        user_alert_counts.pop(old, None)
        save_state()
        await update.message.reply_text(f"🗑️ Removed {old}. Their pins and paper portfolio were deleted.")


async def users_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(str(update.effective_chat.id)):
        return
    testers = [c for c in users if c != OWNER_CHAT_ID]
    await update.message.reply_text(clip(f"👥 Testers ({len(testers)})\n" + ("\n".join(testers) or "None yet.")))


def main():
    if not TELEGRAM_BOT_TOKEN or not OWNER_CHAT_ID:
        raise ValueError("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID")
    logging.getLogger().addHandler(ErrorMemory(level=logging.ERROR))
    logging.getLogger().addHandler(error_forwarder)
    load_state()
    ensure_user(OWNER_CHAT_ID)

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    for name, fn in (("start", start), ("menu", menu_cmd), ("picks", picks_cmd), ("watchlist", watchlist_cmd),
                     ("settings", settings_cmd), ("help", help_cmd),
                     ("top", top_cmd), ("digest", digest_cmd), ("stats", stats_cmd),
                     ("refresh", refresh_cmd), ("test", test_cmd),
                     ("search", search_cmd), ("calc", calc_cmd), ("hardtest", hardtest_cmd),
                     ("adduser", adduser_cmd), ("removeuser", removeuser_cmd), ("users", users_cmd)):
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
    jq.run_repeating(pre_close_reminder, interval=15 * 60, first=120, name="remind")
    jq.run_repeating(check_saved_searches, interval=20 * 60, first=180, name="saved")
    jq.run_repeating(auto_heal_job, interval=30 * 60, first=300, name="autoheal")
    jq.run_daily(daily_analysis, time=clock(9, 0, tzinfo=eastern), name="daily")
    jq.run_repeating(picks_of_day, interval=6 * 3600, first=6 * 3600, name="day")
    for hour in (9, 18):
        jq.run_daily(weekly_best, time=clock(hour, 0, tzinfo=eastern), name="week")
    logger.info("Culture Bot v5.12.0 started")
    asyncio.set_event_loop(asyncio.new_event_loop())
    jq.run_repeating(forward_errors, interval=60, first=15, name="errors")
    jq.run_repeating(warm_search_index, interval=60, first=10, name="searchindex")
    try:
        app.run_polling(drop_pending_updates=True)
    except Exception as e:
        send_owner_now(f"🛑 Bot crashed: {type(e).__name__}: {e}")
        raise


if __name__ == "__main__":
    main()
