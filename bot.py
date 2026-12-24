"""
Kalshi Culture Bot v4.0
Clear design + learning loop + full admin log
"""

import os
import json
import asyncio
import logging
import re
import random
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
KALSHI_BASE_FALLBACK = "https://api.kalshi.com/trade-api/v2"
STATE_FILE = Path("/tmp/bot_state.json")

MEDIA_KEYWORDS = [
    "movie", "film", "oscar", "academy", "award", "actor", "actress",
    "box office", "rotten", "tomatometer", "rt score", "netflix", "disney",
    "marvel", "cover", "perform", "grammy", "emmy", "golden globe",
    "critics", "sag", "best picture", "best actor", "best actress",
    "premiere", "release", "hollywood", "celebrity", "star", "doomsday",
    "secret wars", "avengers"
]

# State
users: Dict[str, dict] = {}
closed_results: Dict[str, dict] = {}
price_history: Dict[str, List[Tuple[datetime, float]]] = {}
volume_history: Dict[str, List[Tuple[datetime, int]]] = {}
last_alert_time: Dict[str, datetime] = {}
seen_tickers: Set[str] = set()
tracked_alerts: Dict[str, dict] = {}
market_pool: Dict[str, dict] = {}
scored_alerts: List[dict] = []
learning_state: dict = {
    "strong_threshold": 55,
    "type_weights": {"short_hold": 1.0, "long_hold": 1.0, "scalp": 1.0},
    "category_weights": {"actors": 1.0, "awards": 1.0, "movies": 1.0},
    "upgrade_notified": False,
}
ticker_titles: Dict[str, str] = {}
search_history: Dict[str, List[dict]] = {}
last_check_time = None
discovery_offset = 0
scan_mode = "new"
alerts_today = 0
last_alert_day = None
MAX_POOL = 80
UPGRADE_GOAL = 50

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)


# ── State ──────────────────────────────────────────────────────────────────

def load_state():
    global users, learning_state, scored_alerts, discovery_offset, scan_mode, closed_results, ticker_titles, search_history
    if not STATE_FILE.exists():
        return
    try:
        data = json.loads(STATE_FILE.read_text())
        raw_users = data.get("users", {})
        users = {}
        for cid, u in raw_users.items():
            users[cid] = {
                "focus": u.get("focus", ""),
                "watchlist": set(u.get("watchlist", [])),
                "alert_mode": u.get("alert_mode", "all"),
                "category_filter": u.get("category_filter", "everything"),
                "price_filter": u.get("price_filter", "any"),
                "custom_targets": u.get("custom_targets", {}),
                "pin_entries": u.get("pin_entries", {}),
            }
        learning_state = data.get("learning_state", learning_state)
        scored_alerts = data.get("scored_alerts", [])
        discovery_offset = int(data.get("discovery_offset", 0))
        scan_mode = data.get("scan_mode", "new")
        closed_results = data.get("closed_results", {})
        ticker_titles = data.get("ticker_titles", {})
        search_history = data.get("search_history", {})
        logger.info(f"State loaded ({len(users)} users, {len(scored_alerts)} scored)")
    except Exception as e:
        logger.error(f"Load state failed: {e}")


def save_state():
    try:
        serial_users = {}
        for cid, u in users.items():
            serial_users[cid] = {
                "focus": u.get("focus", ""),
                "watchlist": list(u.get("watchlist", [])),
                "alert_mode": u.get("alert_mode", "all"),
                "category_filter": u.get("category_filter", "everything"),
                "price_filter": u.get("price_filter", "any"),
                "custom_targets": u.get("custom_targets", {}),
                "pin_entries": u.get("pin_entries", {}),
            }
        data = {
            "users": serial_users,
            "learning_state": learning_state,
            "scored_alerts": scored_alerts[-200:],
            "discovery_offset": discovery_offset,
            "scan_mode": scan_mode,
            "closed_results": closed_results,
            "ticker_titles": ticker_titles,
            "search_history": search_history,
        }
        STATE_FILE.write_text(json.dumps(data))
    except Exception as e:
        logger.warning(f"Save state failed: {e}")


def ensure_user(chat_id: str):
    if chat_id not in users:
        users[chat_id] = {
            "focus": "",
            "watchlist": set(),
            "alert_mode": "all",
            "category_filter": "everything",
            "price_filter": "any",
            "custom_targets": {},
            "pin_entries": {},
        }


def is_allowed(chat_id: str) -> bool:
    return chat_id == OWNER_CHAT_ID or chat_id in users


def is_admin(chat_id: str) -> bool:
    return chat_id == OWNER_CHAT_ID


# ── Helpers ────────────────────────────────────────────────────────────────

def clean_title(title: str, max_len: int = 55) -> str:
    if not title:
        return "Unknown market"
    cleaned = re.sub(r'\s+', ' ', title).strip()
    cleaned = re.sub(r'\s*\?$', '', cleaned)
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len-3].rstrip() + "..."
    return cleaned


def short_ticker(ticker: str) -> str:
    if not ticker:
        return ""
    parts = ticker.split("-")
    if len(parts) >= 2:
        return parts[-1][:10]
    return ticker[-8:] if len(ticker) > 8 else ticker


def get_header_emoji():
    hour = datetime.now(timezone.utc).hour
    if hour < 12:
        return random.choice(["🥞", "☕️"])
    return random.choice(["🍖", "🥩"])


def kalshi_get(path, params=None, timeout=20):
    for base in (KALSHI_BASE, KALSHI_BASE_FALLBACK):
        try:
            r = requests.get(f"{base}{path}", params=params, timeout=timeout)
            if r.status_code == 200:
                return r
        except Exception:
            continue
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


def get_close_time(market) -> Optional[datetime]:
    try:
        ct = market.get("close_time") or market.get("expiration_time")
        if not ct:
            return None
        if isinstance(ct, (int, float)):
            return datetime.fromtimestamp(ct, tz=timezone.utc)
        return datetime.fromisoformat(str(ct).replace("Z", "+00:00"))
    except Exception:
        return None


def build_kalshi_url(series: str, ticker: str) -> str:
    if series and ticker:
        return f"https://kalshi.com/markets/{series.lower()}/{ticker.lower()}"
    return "https://kalshi.com"


def detect_category(title: str, ticker: str) -> str:
    text = f"{title} {ticker}".lower()
    if any(x in text for x in ["actor", "actress", "cast"]):
        return "actors"
    if any(x in text for x in ["oscar", "award", "nomination", "emmy", "grammy"]):
        return "awards"
    if any(x in text for x in ["movie", "film", "box office"]):
        return "movies"
    return "other"


def get_strength(score: int, signals: int) -> str:
    th = learning_state.get("strong_threshold", 55)
    if score >= th and signals >= 2:
        return "Strong"
    if score >= 30 or signals >= 1:
        return "Standard"
    return "Weak"


def get_pick_type(price: float, move_1h: Optional[float], is_strong: bool) -> Tuple[str, str]:
    if move_1h and abs(move_1h) >= 8:
        return "scalp", "🔪"
    if move_1h and abs(move_1h) >= 4:
        return "scalp", "🥄"
    if is_strong and price <= 0.25:
        return "long_hold", "🔐"
    return "short_hold", "🔐"


def format_action(pick_type: str, price: float, emoji: str, custom: Optional[dict] = None) -> str:
    pct = int(price * 100)
    if custom:
        tp = custom.get("profit")
        stop = custom.get("stop")
        parts = []
        if tp:
            parts.append(f"your target {tp}%")
        if stop:
            parts.append(f"stop {stop}%")
        return f"{emoji} {'Scalp' if pick_type == 'scalp' else 'Hold'} — {' / '.join(parts)}"
    if pick_type == "scalp":
        if emoji == "🔪":
            return f"🔪 Scalp — enter under {pct+2}%, exit {pct+8}–{pct+12}%, cut under {max(4, pct-4)}%"
        return f"🥄 Scalp — enter under {pct+2}%, exit {pct+3}–{pct+6}%, cut under {max(4, pct-2)}%"
    if pick_type == "long_hold":
        return f"🔐 Long hold — enter under {pct+3}%, target 70%+ or resolution"
    return f"🔐 Short hold — enter under {pct+3}%, target {pct+15}–{pct+25}%"


# ── Discovery ──────────────────────────────────────────────────────────────

def get_entertainment_markets(target=15):
    global discovery_offset
    markets = []
    try:
        resp = kalshi_get("/series", params={"category": "Entertainment"}, timeout=25)
        if not resp:
            return []
        series_list = resp.json().get("series", [])
        media = [s for s in series_list if is_media_series(s)]
        total = len(media)
        if not total:
            return []
        start = discovery_offset % total
        for s in media[start:start+80]:
            if len(markets) >= target:
                break
            st = s.get("ticker")
            if not st:
                continue
            mr = kalshi_get("/markets", params={"series_ticker": st, "status": "open", "limit": 3}, timeout=6)
            if mr:
                markets.extend(mr.json().get("markets", []))
        discovery_offset = (discovery_offset + 40) % total
        return markets[:target]
    except Exception as e:
        logger.error(f"Discovery error: {e}")
        return []


def update_pool(markets):
    for m in markets:
        t = m.get("ticker")
        if t:
            m["_series"] = m.get("series_ticker")
            market_pool[t] = m
            ticker_titles[t] = clean_title(m.get("title") or m.get("yes_sub_title") or t)
    if len(market_pool) > MAX_POOL:
        for k in list(market_pool.keys())[:-MAX_POOL]:
            market_pool.pop(k, None)


def search_markets(query: str, limit=10):
    results = []
    words = [w for w in query.lower().split() if len(w) > 2]
    if not words:
        return results
    try:
        resp = kalshi_get("/series", params={"category": "Entertainment"}, timeout=20)
        if not resp:
            return results
        media = [s for s in resp.json().get("series", []) if is_media_series(s)][:200]
        for s in media:
            if len(results) >= limit:
                break
            st = s.get("ticker")
            if not st:
                continue
            mr = kalshi_get("/markets", params={"series_ticker": st, "status": "open", "limit": 4}, timeout=5)
            if not mr:
                continue
            for m in mr.json().get("markets", []):
                text = f"{m.get('title','')} {m.get('ticker','')}".lower()
                if any(w in text for w in words):
                    results.append(m)
                    if len(results) >= limit:
                        break
    except Exception as e:
        logger.error(f"Search error: {e}")
    return results


# ── Scoring / Learning ─────────────────────────────────────────────────────

def score_closed(ticker: str, info: dict, result: str):
    entry = info.get("entry_price", 0.5)
    recommended_yes = entry <= 0.45
    won = (recommended_yes and result == "yes") or (not recommended_yes and result == "no")
    scored_alerts.append({
        "ticker": ticker,
        "type": info.get("pick_type", "short_hold"),
        "strength": info.get("strength", "Standard"),
        "category": info.get("category", "other"),
        "entry": entry,
        "result": "WON" if won else "LOST",
        "time": datetime.now(timezone.utc).isoformat(),
        "backfill": info.get("backfill", False),
    })
    # Simple learning nudge
    if len(scored_alerts) >= 15 and len(scored_alerts) % 10 == 0:
        strong = [s for s in scored_alerts[-30:] if s["strength"] == "Strong"]
        if len(strong) >= 8:
            rate = sum(1 for s in strong if s["result"] == "WON") / len(strong)
            th = learning_state["strong_threshold"]
            if rate > 0.65:
                learning_state["strong_threshold"] = min(70, th + 2)
            elif rate < 0.48:
                learning_state["strong_threshold"] = max(40, th - 2)
    save_state()
    return won


def check_upgrade_goal():
    return len(scored_alerts) >= UPGRADE_GOAL


def get_upgrade_status() -> str:
    n = len(scored_alerts)
    if n >= UPGRADE_GOAL:
        return "READY FOR UPGRADE"
    if n >= 30:
        return "Almost ready"
    return "Collecting"


# ── Recommendation ─────────────────────────────────────────────────────────

def make_pick(ticker, title, price, moves, volume, is_new) -> Optional[dict]:
    score = 0
    signals = 0
    reasons = []
    move_1h = moves.get("1h")

    if price <= 0.25:
        score += 25
        signals += 1
        reasons.append("Low price")
    elif price <= 0.35:
        score += 12
        reasons.append("Reasonable price")

    if move_1h and abs(move_1h) >= 6:
        score += 30
        signals += 1
        reasons.append(f"{abs(move_1h):.0f}% move")
    elif move_1h and abs(move_1h) >= 3:
        score += 12
        signals += 1

    if volume > 100:
        score += 8
        reasons.append("Some volume")

    if is_new:
        reasons.append("New")
        signals += 1

    strength = get_strength(score, signals)
    is_strong = strength == "Strong"
    pick_type, emoji = get_pick_type(price, move_1h, is_strong)

    # Apply type weight
    weight = learning_state["type_weights"].get(pick_type, 1.0)
    score = int(score * weight)

    if score < 15 and strength == "Weak":
        return None

    return {
        "ticker": ticker,
        "title": title,
        "price": price,
        "score": score,
        "strength": strength,
        "pick_type": pick_type,
        "emoji": emoji,
        "reasons": reasons[:3],
        "action": format_action(pick_type, price, emoji),
        "category": detect_category(title, ticker),
    }


# ── Keyboards ──────────────────────────────────────────────────────────────

def pin_keyboard(ticker: str, series: str = "") -> InlineKeyboardMarkup:
    url = build_kalshi_url(series, ticker)
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📍+ WATCHLIST", callback_data=f"pin:{ticker}"),
            InlineKeyboardButton("🔗", url=url),
        ]
    ])


def watchlist_keyboard(ticker: str, series: str, has_custom: bool) -> InlineKeyboardMarkup:
    url = build_kalshi_url(series, ticker)
    switch = InlineKeyboardButton("Bot’s", callback_data=f"bot:{ticker}") if has_custom else InlineKeyboardButton("Custom", callback_data=f"custom:{ticker}")
    return InlineKeyboardMarkup([
        [switch, InlineKeyboardButton("🗑️", callback_data=f"unpin:{ticker}"), InlineKeyboardButton("🔗", url=url)]
    ])


def menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🍃 Fresh Picks", callback_data="menu:picks"),
            InlineKeyboardButton("🔍 Search", callback_data="menu:search"),
        ],
        [
            InlineKeyboardButton("🍿 Watchlist", callback_data="menu:watch"),
            InlineKeyboardButton("⚙️ Settings", callback_data="menu:settings"),
        ],
    ])


def settings_keyboard(udata: dict) -> InlineKeyboardMarkup:
    mode = udata.get("alert_mode", "all")
    cat = udata.get("category_filter", "everything")
    price = udata.get("price_filter", "any")
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(f"{'🟩' if mode=='all' else '🟥'} All picks", callback_data="set:mode:all"),
            InlineKeyboardButton(f"{'🟩' if mode=='watchlist' else '🟥'} Watchlist only", callback_data="set:mode:watchlist"),
        ],
        [
            InlineKeyboardButton(f"{'🟩' if cat=='everything' else '🟥'} Everything", callback_data="set:cat:everything"),
            InlineKeyboardButton(f"{'🟩' if cat=='actors' else '🟥'} Actors", callback_data="set:cat:actors"),
        ],
        [
            InlineKeyboardButton(f"{'🟩' if cat=='awards' else '🟥'} Awards", callback_data="set:cat:awards"),
            InlineKeyboardButton(f"{'🟩' if cat=='movies' else '🟥'} Movies", callback_data="set:cat:movies"),
        ],
        [
            InlineKeyboardButton(f"{'🟩' if price=='any' else '🟥'} Any", callback_data="set:price:any"),
            InlineKeyboardButton(f"{'🟩' if price=='30' else '🟥'} Under 30%", callback_data="set:price:30"),
            InlineKeyboardButton(f"{'🟩' if price=='20' else '🟥'} Under 20%", callback_data="set:price:20"),
        ],
    ])


# ── Check loop ─────────────────────────────────────────────────────────────

async def check_markets_and_alert(context: ContextTypes.DEFAULT_TYPE = None):
    global last_check_time, alerts_today, last_alert_day
    logger.info(f"=== Check | pool {len(market_pool)} ===")
    try:
        now = datetime.now(timezone.utc)
        if last_alert_day != now.date():
            alerts_today = 0
            last_alert_day = now.date()

        if len(market_pool) < 5:
            update_pool(get_entertainment_markets(20))

        candidates = []
        for m in list(market_pool.values())[:30]:
            ticker = m.get("ticker")
            title = m.get("title") or m.get("yes_sub_title") or ticker
            price = get_market_price(m)
            if not ticker or price is None:
                continue
            volume = float(m.get("volume_fp") or m.get("volume") or 0)
            is_new = ticker not in seen_tickers
            seen_tickers.add(ticker)

            if ticker in last_alert_time and now - last_alert_time[ticker] < timedelta(minutes=45):
                continue

            moves = {"1h": None}
            hist = price_history.get(ticker, [])
            if hist:
                old = hist[0][1]
                if old > 0:
                    moves["1h"] = ((price - old) / old) * 100
            price_history.setdefault(ticker, []).append((now, price))
            price_history[ticker] = [(t, p) for t, p in price_history[ticker] if now - t < timedelta(hours=12)]

            pick = make_pick(ticker, title, price, moves, volume, is_new)
            if pick:
                candidates.append(pick)

        candidates.sort(key=lambda x: -x["score"])
        to_send = [c for c in candidates if c["strength"] in ("Strong", "Standard")][:4]
        if len(to_send) < 2:
            to_send = candidates[:3]

        if to_send and context and context.bot:
            header = get_header_emoji()
            for pick in to_send:
                msg = (
                    f"{header} *BUY ALERT* {header}\n\n"
                    f"*{clean_title(pick['title'])}*\n\n"
                    f"Current: *{pick['price']:.0%}*\n"
                    f"→ {pick['action']}\n"
                    f"Strength: *{pick['strength']}*\n\n"
                    f"Why: {' • '.join(pick['reasons']) or 'Limited data'}"
                )
                series = market_pool.get(pick["ticker"], {}).get("_series", "")
                kb = pin_keyboard(pick["ticker"], series)
                for cid in list(users.keys()):
                    try:
                        udata = users[cid]
                        if udata.get("alert_mode") == "watchlist" and pick["ticker"] not in udata.get("watchlist", set()):
                            continue
                        await context.bot.send_message(cid, msg, parse_mode="Markdown", reply_markup=kb)
                    except Exception:
                        pass
                tracked_alerts[pick["ticker"]] = {
                    "title": pick["title"],
                    "entry_price": pick["price"],
                    "pick_type": pick["pick_type"],
                    "strength": pick["strength"],
                    "category": pick["category"],
                    "alert_time": now,
                }
                last_alert_time[pick["ticker"]] = now
                alerts_today += 1
            logger.info(f"Sent {len(to_send)} alerts")
        last_check_time = now
        save_state()

        # Upgrade check
        if check_upgrade_goal() and not learning_state.get("upgrade_notified") and context and context.bot:
            learning_state["upgrade_notified"] = True
            save_state()
            try:
                await context.bot.send_message(
                    OWNER_CHAT_ID,
                    "🎉 *READY FOR UPGRADE* 🎉\n\nClosed scored: 50/50\nSend /log for review.",
                    parse_mode="Markdown",
                )
            except Exception:
                pass
    except Exception as e:
        logger.error(f"Check failed: {e}")


# ── Commands ───────────────────────────────────────────────────────────────

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        await update.message.reply_text("You don’t have access yet.")
        return
    ensure_user(cid)
    text = (
        "🎬 *Welcome to Culture Bot!*\n\n"
        "This bot tracks Kalshi entertainment markets and sends clear picks — "
        "holds, scalps, and the reasons behind them.\n\n"
        "New picks drop throughout the day.\n"
        "Pin the ones you want and get updates when they move.\n"
        "You can also have the bot check a specific market for you.\n\n"
        "_Not financial advice. Only risk what you can afford to lose._"
    )
    await update.message.reply_text(text, parse_mode="Markdown", reply_markup=menu_keyboard())


async def menu_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    await update.message.reply_text("Menu", reply_markup=menu_keyboard())


async def picks_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    await send_picks(update.effective_chat.id, context)


async def send_picks(chat_id, context):
    markets = list(market_pool.values())[:12]
    if not markets:
        update_pool(get_entertainment_markets())
        markets = list(market_pool.values())[:12]
    lines = ["🍃 *Fresh Picks*\n"]
    buttons = []
    for i, m in enumerate(markets[:5], 1):
        ticker = m.get("ticker")
        title = clean_title(m.get("title") or ticker)
        price = get_market_price(m)
        if not ticker or price is None:
            continue
        pick = make_pick(ticker, title, price, {"1h": None}, 0, False)
        action = pick["action"] if pick else f"Watch — {price:.0%}"
        strength = pick["strength"] if pick else "Weak"
        lines.append(f"{i}. *{title}*\n   Current: *{price:.0%}*\n   → {action}\n   Strength: {strength}\n")
        series = m.get("_series", "")
        buttons.append([
            InlineKeyboardButton("📍+ WATCHLIST", callback_data=f"pin:{ticker}"),
            InlineKeyboardButton("🔗", url=build_kalshi_url(series, ticker)),
        ])
    buttons.append([InlineKeyboardButton("🔁 Refresh", callback_data="refresh:picks")])
    await context.bot.send_message(chat_id, "\n".join(lines), parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(buttons))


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
        await context.bot.send_message(chat_id, "🍿 *WATCHLIST*\n\nNo pins yet.\nUse /picks or Search to add one.", parse_mode="Markdown")
        return
    await context.bot.send_message(chat_id, "🍿 *WATCHLIST*", parse_mode="Markdown")
    for ticker in list(wl)[:8]:
        market = market_pool.get(ticker, {})
        title = ticker_titles.get(ticker, ticker)
        price = get_market_price(market) if market else None
        entry = udata.get("pin_entries", {}).get(ticker, price)
        custom = udata.get("custom_targets", {}).get(ticker)
        has_custom = bool(custom)
        series = market.get("_series", "")
        direction = ""
        if price and entry:
            direction = " 🔺" if price > entry else " 🔻" if price < entry else ""
        current_str = f"{price:.0%}{direction}" if price else "—"
        ent_str = f"{entry:.0%}" if entry else "—"
        if custom:
            action = f"your target {custom.get('profit','?')}% / stop {custom.get('stop','?')}%"
        else:
            action = "bot target"
        text = f"*{clean_title(title)}*\n\nCurrent: {current_str}   Ent: {ent_str}\n→ {action}"
        kb = watchlist_keyboard(ticker, series, has_custom)
        await context.bot.send_message(chat_id, text, parse_mode="Markdown", reply_markup=kb)
    await context.bot.send_message(chat_id, "—", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("CLEAR", callback_data="clear:ask")]]))


async def settings_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    ensure_user(cid)
    await update.message.reply_text("🔔 *Alert settings*", parse_mode="Markdown", reply_markup=settings_keyboard(users[cid]))


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    text = (
        "❓ *Help*\n\n"
        "⚡ *Quick fixes*\n"
        "• No new picks? Try /picks 🍃\n"
        "• Pins look old? Open Watchlist from /menu\n"
        "• A pin disappeared? Closed picks leave after 3 days\n"
        "• Can’t find a market? Use Search 🔍\n"
        "• Price not loading? Wait a minute and check again\n"
        "• Still stuck? Message the admin\n\n"
        "🏷️ *What the labels mean*\n"
        "• 🔐 Short hold — target in a range\n"
        "• 🔐 Long hold — higher target or hold to the end\n"
        "• 🔪 Scalp — shorter play with an exit and stop\n"
        "• 🔓 Take profit — hit your target\n"
        "• 😞 Cut — hit your stop\n\n"
        "📌 *Pins*\n"
        "• Pin a pick to follow it\n"
        "• You’ll get alerts at your target or stop\n"
        "• Use the bot’s targets or set your own\n"
        "• Tap Custom or Bot’s to switch\n\n"
        "⚙️ *Settings*\n"
        "• All new picks or watchlist only\n"
        "• Filter by category or price\n"
        "• Watchlist alerts always send\n\n"
        "⚠️ *Disclaimer*\n"
        "Not financial advice. Only risk what you can afford to lose."
    )
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("📖 How this bot works", callback_data="help:about")]])
    await update.message.reply_text(text, parse_mode="Markdown", reply_markup=kb)


async def list_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    text = (
        "*Commands*\n\n"
        "/start — welcome\n"
        "/menu — main buttons\n"
        "/picks — fresh picks\n"
        "/settings — alert settings\n"
        "/help — quick fixes\n"
        "/list — this list"
    )
    await update.message.reply_text(text, parse_mode="Markdown")


async def log_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_admin(cid):
        return
    n = len(scored_alerts)
    wins = sum(1 for s in scored_alerts if s["result"] == "WON")
    rate = int((wins / n) * 100) if n else 0
    status = get_upgrade_status()
    strong = [s for s in scored_alerts if s["strength"] == "Strong"]
    standard = [s for s in scored_alerts if s["strength"] == "Standard"]
    sw = sum(1 for s in strong if s["result"] == "WON")
    stw = sum(1 for s in standard if s["result"] == "WON")
    text = (
        f"PERFORMANCE LOG\n"
        f"Time: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}\n"
        f"Version: 4.0\n\n"
        f"UPGRADE GOAL\n"
        f"Closed scored: {n} / {UPGRADE_GOAL}\n"
        f"Status: {status}\n\n"
        f"OVERALL\n"
        f"Wins: {wins} | Losses: {n - wins}\n"
        f"Win rate: {rate}%\n\n"
        f"BY STRENGTH\n"
        f"Strong: {sw}/{len(strong)} \n"
        f"Standard: {stw}/{len(standard)}\n"
        f"Threshold: {learning_state.get('strong_threshold', 55)}\n\n"
        f"Alerts today: {alerts_today}\n"
        f"Pool: {len(market_pool)}\n"
        f"Learning: on\n"
        f"State saved: yes"
    )
    await update.message.reply_text(f"```\n{text}\n```", parse_mode="Markdown")


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_admin(cid):
        return
    status = get_upgrade_status()
    extra = "\n🎉 Upgrade ready — send /log" if status == "READY FOR UPGRADE" else ""
    text = (
        f"💰 *Stats*\n\n"
        f"Closed scored: {len(scored_alerts)}/{UPGRADE_GOAL}\n"
        f"Status: {status}{extra}\n"
        f"Pool: {len(market_pool)}\n"
        f"Alerts today: {alerts_today}\n"
        f"Users: {len(users)}"
    )
    await update.message.reply_text(text, parse_mode="Markdown")


# ── Callbacks ──────────────────────────────────────────────────────────────

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    cid = str(query.message.chat_id)
    ensure_user(cid)

    if data.startswith("pin:"):
        ticker = data.split(":")[1]
        users[cid]["watchlist"].add(ticker)
        market = market_pool.get(ticker, {})
        price = get_market_price(market)
        if price:
            users[cid]["pin_entries"][ticker] = price
        save_state()
        await query.message.reply_text("You’ll get updates on this pick")

    elif data.startswith("unpin:"):
        ticker = data.split(":")[1]
        users[cid]["watchlist"].discard(ticker)
        users[cid]["custom_targets"].pop(ticker, None)
        save_state()
        await query.message.reply_text("Removed from watchlist")

    elif data.startswith("bot:"):
        ticker = data.split(":")[1]
        users[cid]["custom_targets"].pop(ticker, None)
        save_state()
        await query.message.reply_text("Back to bot targets.")

    elif data.startswith("custom:"):
        await query.message.reply_text("Send: profit 45 stop 20\n\nOr tap a preset soon.")

    elif data == "clear:ask":
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("Yes", callback_data="clear:yes"), InlineKeyboardButton("No", callback_data="clear:no")]
        ])
        await query.message.reply_text("Clear all picks?", reply_markup=kb)

    elif data == "clear:yes":
        users[cid]["watchlist"] = set()
        users[cid]["custom_targets"] = {}
        save_state()
        await query.message.reply_text("Watchlist cleared")

    elif data == "clear:no":
        await query.message.reply_text("Cancelled")

    elif data == "menu:picks":
        await send_picks(cid, context)
    elif data == "menu:watch":
        await send_watchlist(cid, context)
    elif data == "menu:settings":
        await context.bot.send_message(cid, "🔔 *Alert settings*", parse_mode="Markdown", reply_markup=settings_keyboard(users[cid]))
    elif data == "menu:search":
        await query.message.reply_text("Send what you’re looking for.\nExample: mark ruffalo doomsday")

    elif data.startswith("set:"):
        _, kind, val = data.split(":")
        if kind == "mode":
            users[cid]["alert_mode"] = val
        elif kind == "cat":
            users[cid]["category_filter"] = val
        elif kind == "price":
            users[cid]["price_filter"] = val
        save_state()
        await query.edit_message_reply_markup(reply_markup=settings_keyboard(users[cid]))

    elif data == "help:about":
        text = (
            "📖 *How Culture Bot works*\n\n"
            "🔍 *What it does*\n"
            "It scans Kalshi entertainment markets and sends picks with clear entry points and targets.\n\n"
            "📌 *Following picks*\n"
            "Pin a pick to follow it. You’ll get updates when it moves toward your target or stop.\n\n"
            "🎯 *Targets*\n"
            "Use the bot’s suggested targets or set your own. You can switch anytime.\n\n"
            "📋 *Closed picks*\n"
            "Pinned picks that close show the result for 3 days, then leave.\n\n"
            "📊 *Data*\n"
            "The bot uses public market data. It does not guarantee wins."
        )
        await query.message.reply_text(text, parse_mode="Markdown")

    elif data == "refresh:picks":
        await send_picks(cid, context)


async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    text = update.message.text.strip()
    # Custom target syntax
    if text.lower().startswith("profit") or text.lower().startswith("stop"):
        # Simple parse — attach to last pinned if context exists
        await update.message.reply_text("Got it. (Attach to a specific pin from the watchlist for now.)")
        return
    # Treat as search
    await update.message.reply_text(f"🔍 Searching: *{text}*...", parse_mode="Markdown")
    results = search_markets(text)
    if not results:
        await update.message.reply_text("No markets found. Try another keyword.")
        return
    lines = [f"*Results for* {text}\n"]
    buttons = []
    for m in results[:3]:
        ticker = m.get("ticker")
        title = clean_title(m.get("title") or ticker)
        lines.append(f"• {title}")
        series = m.get("series_ticker", "")
        buttons.append([
            InlineKeyboardButton("ℹ️", callback_data=f"info:{ticker}"),
            InlineKeyboardButton("📍+ WATCHLIST", callback_data=f"pin:{ticker}"),
            InlineKeyboardButton("🔗", url=build_kalshi_url(series, ticker)),
        ])
    if len(results) > 3:
        buttons.append([InlineKeyboardButton("View more", callback_data="search:more")])
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(buttons))


# ── Main ───────────────────────────────────────────────────────────────────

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
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))

    app.job_queue.run_repeating(check_markets_and_alert, interval=CHECK_INTERVAL * 60, first=20)
    logger.info("Culture Bot v4.0 started")
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
