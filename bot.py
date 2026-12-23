"""
Kalshi Culture Bot - Robust discovery + logging
"""

import os
import asyncio
import logging
import re
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Tuple, Set

import requests
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
OMDB_API_KEY = os.getenv("OMDB_API_KEY", "")
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL_MINUTES", "15"))

KALSHI_BASE = "https://external-api.kalshi.com/trade-api/v2"

price_history: Dict[str, List[Tuple[datetime, float]]] = {}
volume_history: Dict[str, List[Tuple[datetime, int]]] = {}
last_alert_time: Dict[str, datetime] = {}
seen_tickers: Set[str] = set()
watchlist: Set[str] = set()
tracked_alerts: Dict[str, dict] = {}
current_focus: str = "secret wars"
last_check_time = None
recent_feedback = {"good": 0, "bad": 0}
recent_alerts_cache: List[str] = []

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)


def get_entertainment_markets(target_markets=40, max_series=200):
    markets = []
    try:
        logger.info("Fetching Entertainment series...")
        resp = requests.get(
            f"{KALSHI_BASE}/series",
            params={"category": "Entertainment"},
            timeout=25
        )
        resp.raise_for_status()
        series_list = resp.json().get("series", [])
        logger.info(f"Got {len(series_list)} series, scanning up to {max_series}")

        for i, s in enumerate(series_list[:max_series]):
            if len(markets) >= target_markets:
                break
            st = s.get("ticker")
            if not st:
                continue
            try:
                mr = requests.get(
                    f"{KALSHI_BASE}/markets",
                    params={"series_ticker": st, "status": "open", "limit": 5},
                    timeout=8
                )
                if mr.status_code == 200:
                    found = mr.json().get("markets", [])
                    if found:
                        markets.extend(found)
                        logger.info(f"Series {st} added {len(found)} markets (total {len(markets)})")
            except Exception as e:
                logger.debug(f"Series {st} failed: {e}")
                continue

        logger.info(f"Discovery finished: {len(markets)} open markets")
        return markets[:target_markets]
    except Exception as e:
        logger.error(f"Discovery error: {e}")
        return []


def get_market_by_ticker(ticker):
    try:
        resp = requests.get(
            f"{KALSHI_BASE}/markets",
            params={"ticker": ticker, "limit": 1},
            timeout=10
        )
        if resp.status_code == 200:
            markets = resp.json().get("markets", [])
            if markets:
                return markets[0]
        return None
    except Exception:
        return None


def get_market_price(market):
    try:
        yes_bid = market.get("yes_bid_dollars") or market.get("yes_bid")
        yes_ask = market.get("yes_ask_dollars") or market.get("yes_ask")
        last_price = market.get("last_price_dollars") or market.get("last_price")

        def to_float(val):
            if val is None:
                return None
            try:
                return float(val)
            except Exception:
                return None

        yes_bid = to_float(yes_bid)
        yes_ask = to_float(yes_ask)
        last_price = to_float(last_price)

        if yes_bid is not None and yes_ask is not None and yes_bid > 0 and yes_ask > 0:
            mid = (yes_bid + yes_ask) / 2
            return mid if mid <= 1 else mid / 100

        if last_price is not None and last_price > 0:
            return last_price if last_price <= 1 else last_price / 100

        return None
    except Exception:
        return None


def get_open_interest(market):
    try:
        oi = market.get("open_interest_fp") or market.get("open_interest")
        return float(oi) if oi is not None else 0
    except Exception:
        return 0


def get_review_scores(title_hint):
    if not OMDB_API_KEY or not title_hint:
        return None
    try:
        clean = title_hint.lower()
        for w in ["rotten tomatoes", "rt score", "rt", "score", "tomatometer", "will", "the"]:
            clean = clean.replace(w, " ")
        query = " ".join(clean.split()[:6]).strip()
        if len(query) < 3:
            return None

        r = requests.get("https://www.omdbapi.com/", params={
            "apikey": OMDB_API_KEY, "t": query, "type": "movie"
        }, timeout=8)
        data = r.json()
        if data.get("Response") != "True":
            return None

        scores = {}
        for rating in data.get("Ratings", []):
            src = rating.get("Source", "")
            val = rating.get("Value", "")
            if "Rotten Tomatoes" in src:
                scores["rt"] = val
            elif "Metacritic" in src:
                scores["metacritic"] = val
        if scores:
            scores["title"] = data.get("Title")
            return scores
        return None
    except Exception:
        return None


def get_moves(ticker, current_price):
    history = price_history.get(ticker, [])
    now = datetime.now(timezone.utc)
    results = {"1h": None, "4h": None}
    for label, hours in [("1h", 1), ("4h", 4)]:
        relevant = [p for t, p in history if now - t <= timedelta(hours=hours)]
        if relevant and relevant[0] > 0:
            results[label] = ((current_price - relevant[0]) / relevant[0]) * 100
    return results


def get_volume_trend(ticker, current_volume):
    history = volume_history.get(ticker, [])
    if len(history) < 2:
        return "flat"
    old = history[0][1]
    if old <= 0:
        return "flat"
    change = (current_volume - old) / old
    if change > 0.25:
        return "rising"
    if change < -0.15:
        return "falling"
    return "flat"


def detect_market_type(title, ticker):
    text = f"{title} {ticker}".lower()
    if any(x in text for x in ["rotten tomatoes", "rt score", "tomatometer"]):
        return "RT Score"
    if any(x in text for x in ["oscar", "academy", "best actor", "best actress", "best picture", "critics"]):
        return "Awards"
    if any(x in text for x in ["release", "premiere"]):
        return "Release"
    return "Other"


def is_focus_match(title, ticker):
    if not current_focus:
        return False
    text = f"{title} {ticker}".lower()
    return all(word in text for word in current_focus.lower().split())


def is_good_buy_price(price, is_focus, is_watched, market_type):
    if is_focus or is_watched:
        return price <= 0.35
    if market_type in ["Awards", "RT Score"]:
        return price <= 0.28
    return price <= 0.22


def extract_specific_action(title, ticker, price, is_scalp=False):
    text = f"{title} {ticker}".lower()

    score_match = re.search(r'(\d{2,3})\s*%?', text)
    if score_match and any(w in text for w in ["score", "rotten", "rt", "tomatometer", "metacritic"]):
        threshold = score_match.group(1)
        if price <= 0.40:
            return f"Bet the score reaches {threshold}%+ (Buy YES under {int(price*100)+4}%)"
        else:
            return f"Skip — score threshold {threshold}% is already priced high"

    if is_scalp:
        entry = int(price * 100) + 3
        cash_out_low = entry + 6
        cash_out_high = entry + 10
        stop = max(5, entry - 7)
        return (
            f"Scalp — Entry: Buy YES under {entry}%\n"
            f"   Cash out: {cash_out_low}–{cash_out_high}%\n"
            f"   Stop: cut if it drops under {stop}%"
        )

    if price <= 0.25:
        return f"Buy YES under {int(price*100)+4}%"
    elif price >= 0.65:
        return "Skip — too expensive"
    else:
        return "Skip for now"


def make_recommendation(ticker, title, price, moves, reviews, volume, oi, vol_trend, is_watched, is_new, is_focus, market_type):
    score = 0
    reasons = []
    label = None
    confidence = "Medium"
    is_buy = False
    is_scalp = False

    move_1h = moves.get("1h")
    move_4h = moves.get("4h")

    strong_th = 5.5 if (is_focus or is_watched) else 8.5
    normal_th = 4.0 if (is_focus or is_watched) else 6.5

    if move_1h is not None:
        abs_move = abs(move_1h)
        if abs_move >= strong_th:
            label = "Strong Scalp"
            is_scalp = True
            score += 60
            confidence = "High"
            reasons.append(f"Sharp {abs_move:.1f}% in 1h")
        elif abs_move >= normal_th:
            label = "Scalp"
            is_scalp = True
            score += 34
            reasons.append(f"{abs_move:.1f}% in 1h")

    if move_4h is not None and abs(move_4h) >= 11:
        score += 14
        reasons.append(f"{move_4h:+.1f}% in 4h")

    if reviews and "rt" in reviews:
        try:
            rt = int(reviews["rt"].replace("%", ""))
            if rt >= 80 and price < 0.47:
                label = "Hold"
                score += 50
                confidence = "High"
                reasons.append(f"Excellent RT {rt}%")
            elif rt >= 72 and price < 0.44:
                if label is None:
                    label = "Hold"
                score += 30
                reasons.append(f"Strong RT {rt}%")
            elif rt <= 35 and price > 0.60:
                label = "Fade"
                score += 40
                confidence = "High"
                reasons.append(f"Weak RT {rt}%")
        except Exception:
            pass

    if is_new:
        score += 20
        if label is None:
            label = "New Market"
            reasons.append("Just opened")

    if is_focus:
        score += 28
    if is_watched:
        score += 16
    if vol_trend == "rising":
        score += 12
        reasons.append("Volume rising")
    if oi > 5000:
        score += 8

    if is_good_buy_price(price, is_focus, is_watched, market_type):
        is_buy = True
        score += 25
        if label is None:
            label = "Good Buy Price"

    action = extract_specific_action(title, ticker, price, is_scalp=is_scalp)

    if volume < 50 and not is_focus and not is_watched:
        return None, 0, False, None

    if label is None and not is_buy and not is_scalp:
        return None, 0, False, None

    lines = [f"*{title}*", f"`{ticker}`", f"Price: *{price:.0%}*"]

    move_parts = []
    if move_1h is not None:
        move_parts.append(f"1h {move_1h:+.1f}%")
    if move_4h is not None:
        move_parts.append(f"4h {move_4h:+.1f}%")
    if move_parts:
        lines.append(" • ".join(move_parts))

    if reviews and "rt" in reviews:
        lines.append(f"RT: {reviews['rt']}")

    tags = []
    if is_focus: tags.append("Focus")
    if is_watched: tags.append("Watchlist")
    if is_new: tags.append("New")
    if market_type != "Other": tags.append(market_type)
    tags.append(confidence)
    if tags:
        lines.append(" | ".join(tags))

    lines.append(f"\n→ *{action}*")
    if reasons:
        lines.append("Reason: " + " • ".join(reasons))

    return "\n".join(lines), score, is_buy, action


async def check_markets_and_alert(context: ContextTypes.DEFAULT_TYPE = None):
    global last_check_time, recent_alerts_cache
    logger.info("=== Starting market check ===")

    markets = get_entertainment_markets()
    candidates = []
    now = datetime.now(timezone.utc)

    total_markets = len(markets)
    priced_markets = 0
    focus_matches = 0

    logger.info(f"Processing {total_markets} markets")

    for m in markets:
        ticker = m.get("ticker")
        title = m.get("title") or m.get("yes_sub_title") or ticker
        price = get_market_price(m)

        volume = m.get("volume_fp") or m.get("volume_24h_fp") or m.get("volume") or 0
        try:
            volume = float(volume)
        except Exception:
            volume = 0

        oi = get_open_interest(m)

        if not ticker or price is None:
            continue

        priced_markets += 1

        if ticker not in price_history:
            price_history[ticker] = []
        price_history[ticker].append((now, price))
        price_history[ticker] = [(t, p) for t, p in price_history[ticker] if now - t < timedelta(hours=20)]

        if ticker not in volume_history:
            volume_history[ticker] = []
        volume_history[ticker].append((now, volume))
        volume_history[ticker] = [(t, v) for t, v in volume_history[ticker] if now - t < timedelta(hours=6)]

        is_new = ticker not in seen_tickers
        seen_tickers.add(ticker)

        is_focus = is_focus_match(title, ticker)
        if is_focus:
            focus_matches += 1
        is_watched = ticker in watchlist

        cooldown = 40 if is_focus else 70
        if ticker in last_alert_time and now - last_alert_time[ticker] < timedelta(minutes=cooldown):
            continue

        moves = get_moves(ticker, price)
        vol_trend = get_volume_trend(ticker, volume)
        market_type = detect_market_type(title, ticker)

        should_review = is_focus or is_watched or is_new or (moves.get("1h") and abs(moves["1h"]) >= 4)
        reviews = get_review_scores(title) if should_review else None

        result = make_recommendation(
            ticker, title, price, moves, reviews, volume, oi, vol_trend,
            is_watched, is_new, is_focus, market_type
        )
        if result[0] is None:
            continue

        msg, score, is_buy, action = result
        candidates.append((score, ticker, msg, is_buy, title, price, "Scalp" in (action or "")))

    candidates.sort(reverse=True)
    top = candidates[:3]
    last_check_time = now
    recent_alerts_cache = [c[2] for c in top]

    debug_msg = (
        f"🔍 *Debug*\n"
        f"Markets found: {total_markets}\n"
        f"With valid price: {priced_markets}\n"
        f"Focus matches: {focus_matches}\n"
        f"Passed filters: {len(candidates)}"
    )

    logger.info(f"Check complete: {priced_markets} priced, {len(candidates)} passed filters")

    if top and TELEGRAM_CHAT_ID:
        for score, ticker, msg, is_buy, title, price, is_scalp in top:
            tracked_alerts[ticker] = {
                "title": title,
                "entry_price": price,
                "is_scalp": is_scalp,
                "alert_time": now
            }

            if is_buy:
                header = "🟢 *BUY ALERT* 🟢\n\n"
            else:
                header = "🎯 *Culture Alert*\n\n"

            try:
                bot = context.bot if context else None
                if bot:
                    await bot.send_message(
                        chat_id=TELEGRAM_CHAT_ID,
                        text=header + msg,
                        parse_mode="Markdown",
                        disable_web_page_preview=True
                    )
                last_alert_time[ticker] = now
            except Exception as e:
                logger.error(f"Send failed: {e}")

    try:
        bot = context.bot if context else None
        if bot and TELEGRAM_CHAT_ID:
            await bot.send_message(
                chat_id=TELEGRAM_CHAT_ID,
                text=debug_msg,
                parse_mode="Markdown"
            )
    except Exception as e:
        logger.error(f"Debug send failed: {e}")

    if not top:
        logger.info("No alerts passed the bar")


async def review(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not tracked_alerts:
        await update.message.reply_text("No previous alerts to review yet. Run /check first.")
        return

    await update.message.reply_text(f"Reviewing {len(tracked_alerts)} previous markets...")

    lines = ["📋 *Previous Alerts Update*\n"]

    for ticker, info in list(tracked_alerts.items())[:8]:
        market = get_market_by_ticker(ticker)
        current_price = get_market_price(market) if market else None
        entry = info["entry_price"]
        title = info["title"][:50] + "..." if len(info["title"]) > 50 else info["title"]

        if current_price is None:
            status = "Could not refresh"
        else:
            change = ((current_price - entry) / entry) * 100 if entry > 0 else 0
            direction = "↑" if change > 0 else "↓"
            status = f"{direction} {change:+.1f}% from entry ({entry:.0%} → {current_price:.0%})"

            if info["is_scalp"] and change < -8:
                status += "\n   ⚠️ Stop zone — consider cutting"

        lines.append(f"*{title}*")
        lines.append(f"`{ticker}`")
        lines.append(status + "\n")

    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def ideas(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Looking at current markets...")

    markets = get_entertainment_markets(target_markets=40, max_series=200)
    ideas_list = []

    for m in markets:
        ticker = m.get("ticker")
        title = m.get("title") or m.get("yes_sub_title") or ticker
        price = get_market_price(m)
        if not ticker or price is None:
            continue

        volume = m.get("volume_fp") or m.get("volume_24h_fp") or m.get("volume") or 0
        try:
            volume = float(volume)
        except Exception:
            volume = 0

        is_focus = is_focus_match(title, ticker)
        is_new = ticker not in seen_tickers
        market_type = detect_market_type(title, ticker)

        score = 0
        if is_focus:
            score += 30
        if is_new:
            score += 15
        if volume > 200:
            score += 10
        if 0.08 < price < 0.45:
            score += 15
        if market_type in ["Awards", "RT Score"]:
            score += 12

        rec = extract_specific_action(title, ticker, price)
        ideas_list.append((score, title, ticker, price, rec))

    ideas_list.sort(reverse=True)
    top = ideas_list[:6]

    if not top:
        await update.message.reply_text("No open markets found right now. Try /review or /ideas again in a minute.")
        return

    lines = ["💡 *Current Ideas*\n"]
    for i, (_, title, ticker, price, rec) in enumerate(top, 1):
        short_title = title[:55] + "..." if len(title) > 55 else title
        lines.append(f"{i}. *{short_title}*")
        lines.append(f"   `{ticker}`")
        lines.append(f"   Price: *{price:.0%}*")
        lines.append(f"   → *{rec}*\n")

    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "🎯 *Culture Bot*\n\n"
        "*Commands:*\n"
        "/check – Scan now\n"
        "/ideas – Ranked list with clear actions\n"
        "/review – Update on previous alerts\n"
        "/focus [topic] – Set priority\n"
        "/watch [TICKER]\n"
        "/unwatch [TICKER]\n"
        "/watching\n"
        "/summary\n"
        "/status"
    )
    await update.message.reply_text(text, parse_mode="Markdown")


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    focus_display = current_focus.title() if current_focus else "None"
    msg = (
        f"✅ *Status*\n\n"
        f"Focus: *{focus_display}*\n"
        f"Watchlist: {len(watchlist)}\n"
        f"Tracked alerts: {len(tracked_alerts)}\n"
        f"Last check: {last_check_time.strftime('%H:%M UTC') if last_check_time else 'Never'}"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


async def manual_check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Scanning... (25-50 seconds)")
    await check_markets_and_alert(context)
    await update.message.reply_text("Scan finished.")


async def summary(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not recent_alerts_cache:
        await update.message.reply_text("No recent alerts. Run /check first.")
        return
    text = "📋 *Recent Best Alerts*\n\n" + "\n\n————————\n\n".join(recent_alerts_cache)
    await update.message.reply_text(text, parse_mode="Markdown")


async def focus_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global current_focus
    if not context.args:
        current = current_focus.title() if current_focus else "None"
        await update.message.reply_text(
            f"Current Focus: *{current}*\n\n`/focus Secret Wars` or `/focus clear`",
            parse_mode="Markdown"
        )
        return
    query = " ".join(context.args).strip().lower()
    if query in ["clear", "none", "off"]:
        current_focus = ""
        await update.message.reply_text("Focus cleared.")
    else:
        current_focus = query
        await update.message.reply_text(f"Focus set to: *{current_focus.title()}*", parse_mode="Markdown")


async def watch_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /watch TICKER")
        return
    ticker = context.args[0].upper()
    watchlist.add(ticker)
    await update.message.reply_text(f"Added `{ticker}`", parse_mode="Markdown")


async def unwatch_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /unwatch TICKER")
        return
    ticker = context.args[0].upper()
    watchlist.discard(ticker)
    await update.message.reply_text(f"Removed `{ticker}`", parse_mode="Markdown")


async def watching_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not watchlist:
        await update.message.reply_text("Watchlist empty.")
        return
    text = "*Watchlist:*\n" + "\n".join(f"• `{t}`" for t in sorted(watchlist))
    await update.message.reply_text(text, parse_mode="Markdown")


async def good(update: Update, context: ContextTypes.DEFAULT_TYPE):
    recent_feedback["good"] += 1
    await update.message.reply_text("👍 Recorded.")


async def bad(update: Update, context: ContextTypes.DEFAULT_TYPE):
    recent_feedback["bad"] += 1
    await update.message.reply_text("👎 Recorded.")


def main():
    if not TELEGRAM_BOT_TOKEN:
        raise ValueError("TELEGRAM_BOT_TOKEN missing")

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", start))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("check", manual_check))
    app.add_handler(CommandHandler("ideas", ideas))
    app.add_handler(CommandHandler("review", review))
    app.add_handler(CommandHandler("summary", summary))
    app.add_handler(CommandHandler("focus", focus_cmd))
    app.add_handler(CommandHandler("watch", watch_cmd))
    app.add_handler(CommandHandler("unwatch", unwatch_cmd))
    app.add_handler(CommandHandler("watching", watching_cmd))
    app.add_handler(CommandHandler("good", good))
    app.add_handler(CommandHandler("bad", bad))

    job_queue = app.job_queue
    job_queue.run_repeating(check_markets_and_alert, interval=CHECK_INTERVAL * 60, first=15)

    logger.info("Culture Bot started")

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    app.run_polling()


if __name__ == "__main__":
    main()
