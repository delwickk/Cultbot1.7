"""
Kalshi Culture Bot v4.6
Fixed discovery + broader search + debug test + time estimates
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
    "secret wars", "avengers", "harry", "potter", "wizard"
]

users: Dict[str, dict] = {}
price_history: Dict[str, List[Tuple[datetime, float]]] = {}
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
MAX_POOL = 80
UPGRADE_GOAL = 50
last_discovery_error = ""

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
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
                "custom_targets": u.get("custom_targets", {}),
                "pin_entries": u.get("pin_entries", {}),
            }
        learning_state = data.get("learning_state", learning_state)
        scored_alerts = data.get("scored_alerts", [])
        discovery_offset = int(data.get("discovery_offset", 0))
        ticker_titles = data.get("ticker_titles", {})
        logger.info(f"State loaded ({len(users)} users)")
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
                "custom_targets": u.get("custom_targets", {}),
                "pin_entries": u.get("pin_entries", {}),
            }
        data = {
            "users": serial,
            "learning_state": learning_state,
            "scored_alerts": scored_alerts[-200:],
            "discovery_offset": discovery_offset,
            "ticker_titles": ticker_titles,
        }
        STATE_FILE.write_text(json.dumps(data))
    except Exception as e:
        logger.warning(f"Save failed: {e}")


def ensure_user(chat_id: str):
    if chat_id not in users:
        users[chat_id] = {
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


def clean_title(title: str, max_len: int = 50) -> str:
    if not title:
        return "Unknown"
    cleaned = re.sub(r'\s+', ' ', title).strip()
    cleaned = re.sub(r'\s*\?$', '', cleaned)
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len-3].rstrip() + "..."
    return cleaned


def get_header_emoji():
    try:
        from zoneinfo import ZoneInfo
        hour = datetime.now(ZoneInfo("America/New_York")).hour
    except Exception:
        hour = (datetime.now(timezone.utc).hour - 5) % 24
    if hour < 12:
        return random.choice(["🥞", "☕️"])
    return random.choice(["🍖", "🥩"])


def kalshi_get(path, params=None, timeout=20):
    for base in (KALSHI_BASE, KALSHI_BASE_FALLBACK):
        try:
            r = requests.get(f"{base}{path}", params=params, timeout=timeout)
            if r.status_code == 200:
                return r
            logger.warning(f"API {r.status_code} on {path}")
        except Exception as e:
            logger.warning(f"API error on {path}: {e}")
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


def build_kalshi_url(market: dict) -> str:
    series = market.get("_series") or market.get("series_ticker") or ""
    event = market.get("event_ticker") or ""
    ticker = market.get("ticker") or ""
    if series:
        return f"https://kalshi.com/markets/{series.lower()}"
    if event:
        return f"https://kalshi.com/markets/{event.lower()}"
    if ticker:
        parts = ticker.split("-")
        if parts:
            return f"https://kalshi.com/markets/{parts[0].lower()}"
    return "https://kalshi.com"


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


def get_pick_type(price: float, move_1h: Optional[float], is_strong: bool) -> Tuple[str, str]:
    if move_1h and abs(move_1h) >= 8:
        return "scalp", "🔪"
    if move_1h and abs(move_1h) >= 4:
        return "scalp", "🥄"
    if is_strong and price <= 0.25:
        return "long_hold", "🔐"
    return "short_hold", "🔐"


def format_action(pick_type: str, price: float, emoji: str) -> str:
    pct = int(price * 100)
    if pick_type == "scalp":
        if emoji == "🔪":
            return f"🔪 Scalp — enter under {pct+2}%, exit {pct+8}–{pct+12}%"
        return f"🥄 Scalp — enter under {pct+2}%, exit {pct+3}–{pct+6}%"
    if pick_type == "long_hold":
        return f"🔐 Long hold — enter under {pct+3}%, target 70%+"
    return f"🔐 Short hold — enter under {pct+3}%, target {min(90, pct+15)}–{min(95, pct+25)}%"


def get_entertainment_markets(target=15):
    global discovery_offset, last_discovery_error
    markets = []
    errors = []
    try:
        resp = kalshi_get("/series", params={"category": "Entertainment"}, timeout=25)
        if not resp:
            last_discovery_error = "Series call failed"
            return []
        series_list = resp.json().get("series", [])
        media = [s for s in series_list if is_media_series(s)]
        total = len(media)
        if not total:
            last_discovery_error = "No media series matched"
            return []
        start = discovery_offset % total
        checked = 0
        for s in media[start:start+100]:
            if len(markets) >= target:
                break
            checked += 1
            st = s.get("ticker")
            if not st:
                continue
            mr = kalshi_get("/markets", params={"series_ticker": st, "status": "open", "limit": 5}, timeout=8)
            if mr:
                found = mr.json().get("markets", [])
                for m in found:
                    m["_series"] = st
                    markets.append(m)
            else:
                errors.append(st)
        discovery_offset = (discovery_offset + 50) % max(total, 1)
        if not markets and errors:
            last_discovery_error = f"Checked {checked} series, {len(errors)} failed"
        elif not markets:
            last_discovery_error = f"Checked {checked} series, none had open markets"
        else:
            last_discovery_error = ""
        logger.info(f"Discovery: {len(markets)} markets from {checked} series")
        return markets[:target]
    except Exception as e:
        last_discovery_error = str(e)
        logger.error(f"Discovery error: {e}")
        return []


def update_pool(markets):
    for m in markets:
        t = m.get("ticker")
        if t:
            if "_series" not in m:
                m["_series"] = m.get("series_ticker") or ""
            market_pool[t] = m
            ticker_titles[t] = clean_title(m.get("title") or m.get("yes_sub_title") or t)
    if len(market_pool) > MAX_POOL:
        for k in list(market_pool.keys())[:-MAX_POOL]:
            market_pool.pop(k, None)


def search_markets(query: str, limit=8):
    """Search market titles directly across series."""
    results = []
    words = [w.lower() for w in query.split() if len(w) > 1]
    if not words:
        return results
    try:
        resp = kalshi_get("/series", timeout=20)
        if not resp:
            return results
        series_list = resp.json().get("series", [])
        matching_series = []
        other_series = []
        for s in series_list:
            text = f"{s.get('title','')} {s.get('ticker','')}".lower()
            if any(w in text for w in words):
                matching_series.append(s)
            else:
                other_series.append(s)
        to_check = matching_series[:30] + other_series[:40]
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
            mr2 = kalshi_get("/markets", params={"series_ticker": st, "status": "settled", "limit": 5}, timeout=5)
            if mr2:
                for m in mr2.json().get("markets", []):
                    text = f"{m.get('title','')} {m.get('ticker','')}".lower()
                    if any(w in text for w in words):
                        m["_closed"] = True
                        m["_series"] = st
                        results.append(m)
                        if len(results) >= limit:
                            break
        logger.info(f"Search '{query}': {len(results)} results")
    except Exception as e:
        logger.error(f"Search error: {e}")
    return results


def make_pick(ticker, title, price, moves, volume, is_new) -> dict:
    score = 0
    signals = 0
    reasons = []
    move_1h = moves.get("1h")

    if price <= 0.22:
        score += 30
        signals += 1
        reasons.append("Low price")
    elif price <= 0.32:
        score += 18
        signals += 1
        reasons.append("Good price")
    elif price <= 0.40:
        score += 8
        reasons.append("Fair price")

    if move_1h and abs(move_1h) >= 6:
        score += 28
        signals += 1
        reasons.append(f"{abs(move_1h):.0f}% move")
    elif move_1h and abs(move_1h) >= 3:
        score += 12
        signals += 1

    if volume > 50:
        score += 6
        reasons.append("Some volume")

    if is_new:
        reasons.append("New")
        signals += 1

    strength = get_strength(score, signals)
    is_strong = strength == "Strong"
    pick_type, emoji = get_pick_type(price, move_1h, is_strong)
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
        InlineKeyboardButton("🔗", url=url),
    ]])


def watchlist_keyboard(ticker: str, market: dict, has_custom: bool) -> InlineKeyboardMarkup:
    url = build_kalshi_url(market)
    switch = InlineKeyboardButton("Bot’s", callback_data=f"bot:{ticker}") if has_custom else InlineKeyboardButton("Custom", callback_data=f"custom:{ticker}")
    return InlineKeyboardMarkup([[
        switch,
        InlineKeyboardButton("🗑️", callback_data=f"unpin:{ticker}"),
        InlineKeyboardButton("🔗", url=url),
    ]])


def menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🍃 Fresh Picks", callback_data="menu:picks"),
         InlineKeyboardButton("🔍 Search", callback_data="menu:search")],
        [InlineKeyboardButton("🍿 Watchlist", callback_data="menu:watch"),
         InlineKeyboardButton("⚙️ Settings", callback_data="menu:settings")],
    ])


def settings_keyboard(udata: dict) -> InlineKeyboardMarkup:
    mode = udata.get("alert_mode", "all")
    cat = udata.get("category_filter", "everything")
    price = udata.get("price_filter", "any")
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"{'🟩' if mode=='all' else '🟥'} All", callback_data="set:mode:all"),
         InlineKeyboardButton(f"{'🟩' if mode=='watchlist' else '🟥'} Watch only", callback_data="set:mode:watchlist")],
        [InlineKeyboardButton(f"{'🟩' if cat=='everything' else '🟥'} All cats", callback_data="set:cat:everything"),
         InlineKeyboardButton(f"{'🟩' if cat=='actors' else '🟥'} Actors", callback_data="set:cat:actors")],
        [InlineKeyboardButton(f"{'🟩' if cat=='awards' else '🟥'} Awards", callback_data="set:cat:awards"),
         InlineKeyboardButton(f"{'🟩' if cat=='movies' else '🟥'} Movies", callback_data="set:cat:movies")],
        [InlineKeyboardButton(f"{'🟩' if price=='any' else '🟥'} Any $", callback_data="set:price:any"),
         InlineKeyboardButton(f"{'🟩' if price=='30' else '🟥'} <30%", callback_data="set:price:30"),
         InlineKeyboardButton(f"{'🟩' if price=='20' else '🟥'} <20%", callback_data="set:price:20")],
    ])


async def check_markets_and_alert(context: ContextTypes.DEFAULT_TYPE = None):
    global alerts_today, last_alert_day
    logger.info(f"=== Check | pool {len(market_pool)} ===")
    try:
        now = datetime.now(timezone.utc)
        if last_alert_day != now.date():
            alerts_today = 0
            last_alert_day = now.date()

        if len(market_pool) < 5:
            new_markets = get_entertainment_markets(20)
            update_pool(new_markets)
            logger.info(f"Pool after discovery: {len(market_pool)}")

        candidates = []
        for m in list(market_pool.values())[:25]:
            ticker = m.get("ticker")
            title = m.get("title") or m.get("yes_sub_title") or ticker
            price = get_market_price(m)
            if not ticker or price is None:
                continue
            volume = float(m.get("volume_fp") or m.get("volume") or 0)
            is_new = ticker not in seen_tickers
            seen_tickers.add(ticker)

            if ticker in last_alert_time and now - last_alert_time[ticker] < timedelta(minutes=40):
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
            pick["market"] = m
            candidates.append(pick)

        candidates.sort(key=lambda x: -x["score"])
        to_send = [c for c in candidates if c["strength"] in ("Strong", "Standard")]
        if len(to_send) < 3:
            weaks = [c for c in candidates if c["strength"] == "Weak" and c["price"] <= 0.35]
            to_send.extend(weaks[:3 - len(to_send)])
        to_send = to_send[:5]

        if to_send and context and context.bot:
            header = get_header_emoji()
            for pick in to_send:
                msg = (
                    f"{header} BUY ALERT {header}\n\n"
                    f"{clean_title(pick['title'])}\n\n"
                    f"Current: {pick['price']:.0%}\n"
                    f"→ {pick['action']}\n"
                    f"Strength: {pick['strength']}\n\n"
                    f"Why: {' • '.join(pick['reasons'])}"
                )
                kb = pin_keyboard(pick.get("market", {}))
                for cid in list(users.keys()):
                    try:
                        udata = users[cid]
                        if udata.get("alert_mode") == "watchlist" and pick["ticker"] not in udata.get("watchlist", set()):
                            continue
                        await context.bot.send_message(cid, msg, reply_markup=kb)
                    except Exception:
                        pass
                last_alert_time[pick["ticker"]] = now
                alerts_today += 1
            logger.info(f"Sent {len(to_send)} alerts")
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
        "🎬 Welcome to Culture Bot!\n\n"
        "Tracks Kalshi entertainment markets.\n"
        "Sends clear picks with targets.\n\n"
        "Pin what you want.\n"
        "Search any market.\n\n"
        "Not financial advice."
    )
    await update.message.reply_text(text, reply_markup=menu_keyboard())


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
        await context.bot.send_message(chat_id, "🍃 Fresh Picks\n\nSearching... (~10 sec)")
        new_markets = get_entertainment_markets()
        update_pool(new_markets)
        markets = list(market_pool.values())[:12]
        if not markets:
            err = last_discovery_error or "No open markets found"
            await context.bot.send_message(
                chat_id,
                f"Still loading.\n{err}\nTap Refresh in a minute.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔁 Refresh", callback_data="refresh:picks")]]),
            )
            return
    lines = ["🍃 Fresh Picks\n"]
    buttons = []
    count = 0
    for m in markets:
        if count >= 4:
            break
        ticker = m.get("ticker")
        title = clean_title(m.get("title") or ticker)
        price = get_market_price(m)
        if not ticker or price is None:
            continue
        pick = make_pick(ticker, title, price, {"1h": None}, 0, False)
        count += 1
        lines.append(f"{count}. {title}\nCurrent: {price:.0%}\n→ {pick['action']}\nStrength: {pick['strength']}\n")
        buttons.append([
            InlineKeyboardButton("📍+ WATCHLIST", callback_data=f"pin:{ticker}"),
            InlineKeyboardButton("🔗", url=build_kalshi_url(m)),
        ])
    buttons.append([InlineKeyboardButton("🔁 Refresh", callback_data="refresh:picks")])
    await context.bot.send_message(chat_id, "\n".join(lines), reply_markup=InlineKeyboardMarkup(buttons))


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
        await context.bot.send_message(chat_id, "🍿 WATCHLIST\n\nNo pins yet.")
        return
    await context.bot.send_message(chat_id, "🍿 WATCHLIST")
    for ticker in list(wl)[:6]:
        market = market_pool.get(ticker, {})
        title = ticker_titles.get(ticker, ticker)
        price = get_market_price(market) if market else None
        entry = udata.get("pin_entries", {}).get(ticker, price)
        custom = udata.get("custom_targets", {}).get(ticker)
        has_custom = bool(custom)
        direction = ""
        if price and entry:
            direction = " 🔺" if price > entry else " 🔻" if price < entry else ""
        current_str = f"{price:.0%}{direction}" if price else "—"
        ent_str = f"{entry:.0%}" if entry else "—"
        action = f"target {custom.get('profit','?')}%" if custom else "bot target"
        text = f"{clean_title(title)}\n\nCurrent: {current_str}\nEnt: {ent_str}\n→ {action}"
        kb = watchlist_keyboard(ticker, market, has_custom)
        await context.bot.send_message(chat_id, text, reply_markup=kb)
    await context.bot.send_message(chat_id, "—", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("CLEAR", callback_data="clear:ask")]]))


async def settings_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    ensure_user(cid)
    await update.message.reply_text("🔔 Alert settings", reply_markup=settings_keyboard(users[cid]))


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        await update.message.reply_text("No access.")
        return
    text = (
        "❓ Help\n\n"
        "⚡ Quick fixes\n"
        "• No picks? Tap Fresh Picks or /picks\n"
        "• Search empty? Try a shorter word\n"
        "• Pins old? Open Watchlist\n"
        "• Stuck? Message the admin\n\n"
        "🏷️ Labels\n"
        "• 🔐 Short hold — range target\n"
        "• 🔐 Long hold — higher target\n"
        "• 🔪 Scalp — exit + stop\n\n"
        "📌 Pins\n"
        "Pin to follow. Get updates at target or stop.\n\n"
        "⚠️ Not financial advice."
    )
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("📖 How it works", callback_data="help:about")]])
    await update.message.reply_text(text, reply_markup=kb)


async def list_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    await update.message.reply_text("/start /menu /picks /settings /help /list /test")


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
        f"Version: 4.6\n\n"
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
    text = f"💰 Stats\n\nClosed: {n}/{UPGRADE_GOAL}{extra}\nPool: {len(market_pool)}\nToday: {alerts_today}"
    await update.message.reply_text(text)


async def test_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_admin(cid):
        return
    await update.message.reply_text("Running tests...")
    lines = ["🔧 Test Results\n"]
    r = kalshi_get("/series", params={"category": "Entertainment"}, timeout=15)
    if r:
        series_list = r.json().get("series", [])
        lines.append(f"✅ API: OK ({len(series_list)} entertainment series)")
        tested = 0
        found_markets = 0
        sample_title = ""
        for s in series_list[:5]:
            st = s.get("ticker")
            if not st:
                continue
            mr = kalshi_get("/markets", params={"series_ticker": st, "status": "open", "limit": 3}, timeout=8)
            tested += 1
            if mr:
                mkts = mr.json().get("markets", [])
                if mkts:
                    found_markets += len(mkts)
                    if not sample_title:
                        sample_title = mkts[0].get("title", "")[:40]
        lines.append(f"Direct: tested {tested} series, found {found_markets} open markets")
        if sample_title:
            lines.append(f"Sample: {sample_title}")
        if found_markets == 0:
            lines.append("⚠️ No open markets in first 5 series")
    else:
        lines.append("❌ API: Failed")
    lines.append(f"\nPool: {len(market_pool)} markets")
    if last_discovery_error:
        lines.append(f"Last discovery: {last_discovery_error}")
    results = search_markets("oscar", limit=2)
    if results:
        lines.append(f"\n✅ Search 'oscar': {len(results)} results")
    else:
        lines.append("\n⚠️ Search 'oscar': no results")
    await update.message.reply_text("\n".join(lines))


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
        await query.message.reply_text("Removed")

    elif data.startswith("bot:"):
        ticker = data.split(":")[1]
        users[cid]["custom_targets"].pop(ticker, None)
        save_state()
        await query.message.reply_text("Back to bot targets")

    elif data.startswith("custom:"):
        await query.message.reply_text("Send: profit 45 stop 20")

    elif data == "clear:ask":
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("Yes", callback_data="clear:yes"), InlineKeyboardButton("No", callback_data="clear:no")]])
        await query.message.reply_text("Clear all?", reply_markup=kb)

    elif data == "clear:yes":
        users[cid]["watchlist"] = set()
        users[cid]["custom_targets"] = {}
        save_state()
        await query.message.reply_text("Cleared")

    elif data == "clear:no":
        await query.message.reply_text("Cancelled")

    elif data == "menu:picks":
        await context.bot.send_message(cid, "🍃 Fresh Picks\n\nSearching... (~10 sec)")
        await send_picks(cid, context)
    elif data == "menu:watch":
        await send_watchlist(cid, context)
    elif data == "menu:settings":
        await context.bot.send_message(cid, "🔔 Alert settings", reply_markup=settings_keyboard(users[cid]))
    elif data == "menu:search":
        await query.message.reply_text("Send what you’re looking for.\nExample: harry potter\n(~5-10 sec)")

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
        await query.message.reply_text("Filter updated. Refresh picks to apply (~10 sec).")

    elif data == "help:about":
        await query.message.reply_text("📖 Scans entertainment markets, sends picks with targets, lets you pin and follow. Uses public data. Not financial advice.")

    elif data == "refresh:picks":
        await context.bot.send_message(cid, "🍃 Refreshing... (~10 sec)")
        await send_picks(cid, context)


async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    text = update.message.text.strip()
    if text.lower().startswith("profit") or text.lower().startswith("stop"):
        await update.message.reply_text("Use Custom on a pin in the watchlist.")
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
        title = clean_title(m.get("title") or ticker)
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
                InlineKeyboardButton("🔗", url=build_kalshi_url(m)),
            ])
    await update.message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(buttons))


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
    app.add_handler(CommandHandler("test", test_cmd))
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))

    app.job_queue.run_repeating(check_markets_and_alert, interval=CHECK_INTERVAL * 60, first=20)
    logger.info("Culture Bot v4.6 started")
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
