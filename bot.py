"""
Kalshi Culture Bot v2.4
Clearer recommendations for subscription use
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
market_pool: Dict[str, dict] = {}
quality_score: Dict[str, int] = {}
self_test_results: Dict[str, dict] = {}
current_focus: str = "secret wars"
last_check_time = None
recent_feedback = {"good": 0, "bad": 0}
recent_alerts_cache: List[str] = []

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)


def get_entertainment_markets(target_markets=25, max_series=180):
    markets = []
    try:
        resp = requests.get(
            f"{KALSHI_BASE}/series",
            params={"category": "Entertainment"},
            timeout=25
        )
        resp.raise_for_status()
        series_list = resp.json().get("series", [])[:max_series]

        for s in series_list:
            if len(markets) >= target_markets:
                break
            st = s.get("ticker")
            if not st:
                continue
            try:
                mr = requests.get(
                    f"{KALSHI_BASE}/markets",
                    params={"series_ticker": st, "status": "open", "limit": 5},
                    timeout=7
                )
                if mr.status_code == 200:
                    found = mr.json().get("markets", [])
                    if found:
                        markets.extend(found)
            except Exception:
                continue
        logger.info(f"Discovery: {len(markets)} markets")
        return markets[:target_markets]
    except Exception as e:
        logger.error(f"Discovery error: {e}")
        return []


def search_markets(query: str, limit=12):
    results = []
    q_words = [w for w in query.lower().split() if len(w) > 2]
    if not q_words:
        return results
    try:
        resp = requests.get(
            f"{KALSHI_BASE}/series",
            params={"category": "Entertainment"},
            timeout=20
        )
        series_list = resp.json().get("series", [])[:200]
        for s in series_list:
            if len(results) >= limit:
                break
            st = s.get("ticker")
            if not st:
                continue
            try:
                mr = requests.get(
                    f"{KALSHI_BASE}/markets",
                    params={"series_ticker": st, "status": "open", "limit": 6},
                    timeout=5
                )
                if mr.status_code != 200:
                    continue
                for m in mr.json().get("markets", []):
                    title = (m.get("title") or m.get("yes_sub_title") or "").lower()
                    ticker = (m.get("ticker") or "").lower()
                    text = f"{title} {ticker}"
                    if any(w in text for w in q_words):
                        results.append(m)
                        if len(results) >= limit:
                            break
            except Exception:
                continue
    except Exception as e:
        logger.error(f"Search error: {e}")
    return results


def update_pool_from_discovery(markets):
    for m in markets:
        ticker = m.get("ticker")
        if ticker:
            m["_series"] = m.get("series_ticker")
            market_pool[ticker] = m


def retest_pool():
    if not market_pool:
        return
    refreshed = 0
    for ticker in list(market_pool.keys())[:20]:
        info = market_pool.get(ticker, {})
        series = info.get("_series") or info.get("series_ticker")
        if not series:
            continue
        try:
            mr = requests.get(
                f"{KALSHI_BASE}/markets",
                params={"series_ticker": series, "status": "open", "limit": 8},
                timeout=6
            )
            if mr.status_code == 200:
                for m in mr.json().get("markets", []):
                    if m.get("ticker") == ticker:
                        m["_series"] = series
                        market_pool[ticker] = m
                        refreshed += 1
                        break
        except Exception:
            continue
    logger.info(f"Retest: refreshed {refreshed}")


def run_self_test():
    if not tracked_alerts:
        return
    tested = 0
    for ticker, info in list(tracked_alerts.items())[:15]:
        if ticker in self_test_results:
            continue
        series = market_pool.get(ticker, {}).get("_series")
        if not series:
            continue
        try:
            for status in ["closed", "settled"]:
                mr = requests.get(
                    f"{KALSHI_BASE}/markets",
                    params={"series_ticker": series, "status": status, "limit": 10},
                    timeout=6
                )
                if mr.status_code != 200:
                    continue
                for m in mr.json().get("markets", []):
                    if m.get("ticker") == ticker:
                        result = (m.get("result") or "").lower()
                        if result not in ["yes", "no"]:
                            continue
                        entry = info.get("entry_price", 0.5)
                        recommended_yes = entry <= 0.40
                        correct = (recommended_yes and result == "yes") or (not recommended_yes and result == "no")
                        self_test_results[ticker] = {
                            "recommended_yes": recommended_yes,
                            "result": result,
                            "correct": correct
                        }
                        quality_score[ticker] = quality_score.get(ticker, 0) + (2 if correct else -1)
                        tested += 1
                        break
                if ticker in self_test_results:
                    break
        except Exception:
            continue
    if tested:
        logger.info(f"Self-test: scored {tested} closed markets")


def get_focus_candidates():
    candidates = []
    for ticker, m in market_pool.items():
        title = m.get("title") or m.get("yes_sub_title") or ticker
        is_focus = is_focus_match(title, ticker)
        is_watched = ticker in watchlist
        q = quality_score.get(ticker, 0)
        if is_focus or is_watched or q >= 1:
            candidates.append(m)
    return candidates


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
        return price <= 0.32
    if market_type in ["Awards", "RT Score"]:
        return price <= 0.25
    return price <= 0.20


def extract_specific_action(title, ticker, price, is_scalp=False, is_good_entry=False):
    text = f"{title} {ticker}".lower()

    score_match = re.search(r'(\d{2,3})\s*%?', text)
    if score_match and any(w in text for w in ["score", "rotten", "rt", "tomatometer", "metacritic"]):
        threshold = score_match.group(1)
        if price <= 0.35:
            return f"Good Entry — Bet score reaches {threshold}%+ (Buy YES under {int(price*100)+3}%)"
        else:
            return f"Skip — {threshold}% threshold already priced high"

    if is_scalp:
        entry = int(price * 100) + 2
        cash_out_low = entry + 5
        cash_out_high = entry + 9
        stop = max(4, entry - 6)
        return (
            f"Scalp — Entry: Buy YES under {entry}%\n"
            f"   Cash out: {cash_out_low}–{cash_out_high}%\n"
            f"   Stop: cut under {stop}%"
        )

    if is_good_entry or price <= 0.22:
        return f"Good Entry — Buy YES under {int(price*100)+3}%"
    elif price >= 0.60:
        return "Skip — price too high"
    else:
        return "Skip for now"


def make_recommendation(ticker, title, price, moves, reviews, volume, oi, vol_trend, is_watched, is_new, is_focus, market_type):
    score = 0
    reasons = []
    label = None
    confidence = "Medium"
    is_buy = False
    is_scalp = False
    is_good_entry = False

    q = quality_score.get(ticker, 0)
    if q > 0:
        score += q * 10
        reasons.append("Prior calls on this market scored well")
    elif q < 0:
        score += q * 6

    move_1h = moves.get("1h")
    move_4h = moves.get("4h")

    strong_th = 6.0 if (is_focus or is_watched) else 9.0
    normal_th = 4.5 if (is_focus or is_watched) else 7.0

    if move_1h is not None:
        abs_move = abs(move_1h)
        if abs_move >= strong_th:
            label = "Strong Scalp"
            is_scalp = True
            score += 65
            confidence = "High"
            reasons.append(f"Sharp {abs_move:.1f}% move in the last hour")
        elif abs_move >= normal_th:
            label = "Scalp"
            is_scalp = True
            score += 38
            reasons.append(f"{abs_move:.1f}% move in the last hour")

    if move_4h is not None and abs(move_4h) >= 12:
        score += 15
        reasons.append(f"{move_4h:+.1f}% over 4 hours")

    if reviews and "rt" in reviews:
        try:
            rt = int(reviews["rt"].replace("%", ""))
            if rt >= 82 and price < 0.45:
                label = "Hold"
                score += 55
                confidence = "High"
                reasons.append(f"Strong reviews (RT {rt}%) and price still reasonable")
            elif rt >= 75 and price < 0.42:
                if label is None:
                    label = "Hold"
                score += 32
                reasons.append(f"Solid reviews (RT {rt}%)")
            elif rt <= 32 and price > 0.62:
                label = "Fade"
                score += 42
                confidence = "High"
                reasons.append(f"Weak reviews (RT {rt}%) while price is elevated")
        except Exception:
            pass

    if is_good_buy_price(price, is_focus, is_watched, market_type):
        is_good_entry = True
        is_buy = True
        score += 28
        if label is None:
            label = "Good Entry"
        reasons.append(f"Price at {price:.0%} is low relative to typical range")

    if is_focus:
        score += 32
        reasons.append("Matches your current focus")
    if is_watched:
        score += 20
        reasons.append("On your watchlist")
    if vol_trend == "rising":
        score += 14
        reasons.append("Volume is rising")
    if oi > 8000:
        score += 10
        reasons.append("Decent open interest")

    if is_new and not reasons:
        reasons.append("Newly listed")

    action = extract_specific_action(title, ticker, price, is_scalp=is_scalp, is_good_entry=is_good_entry)

    if volume < 60 and not is_focus and not is_watched and q <= 0:
        return None, 0, False, None

    if score < 25 and not is_focus and not is_watched:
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
        lines.append("Why: " + " • ".join(reasons))

    return "\n".join(lines), score, is_buy, action


async def check_markets_and_alert(context: ContextTypes.DEFAULT_TYPE = None):
    global last_check_time, recent_alerts_cache
    logger.info("=== Starting check ===")

    new_markets = get_entertainment_markets()
    update_pool_from_discovery(new_markets)
    retest_pool()
    run_self_test()

    focus_markets = get_focus_candidates()
    all_markets = list(market_pool.values())
    combined = focus_markets + [m for m in all_markets if m not in focus_markets]

    candidates = []
    now = datetime.now(timezone.utc)

    total_markets = len(combined)
    priced_markets = 0
    focus_matches = 0

    for m in combined[:45]:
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
        price_history[ticker] = [(t, p) for t, p in price_history[ticker] if now - t < timedelta(hours=24)]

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

        cooldown = 30 if is_focus else 55
        if ticker in last_alert_time and now - last_alert_time[ticker] < timedelta(minutes=cooldown):
            continue

        moves = get_moves(ticker, price)
        vol_trend = get_volume_trend(ticker, volume)
        market_type = detect_market_type(title, ticker)

        should_review = is_focus or is_watched or is_new or (moves.get("1h") and abs(moves["1h"]) >= 5)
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
        f"Pool size: {len(market_pool)}\n"
        f"Markets checked: {total_markets}\n"
        f"With valid price: {priced_markets}\n"
        f"Focus matches: {focus_matches}\n"
        f"Passed filters: {len(candidates)}\n"
        f"Self-tests scored: {len(self_test_results)}"
    )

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


async def search_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /search Mark Ruffalo Doomsday")
        return
    query = " ".join(context.args)
    await update.message.reply_text(f"Searching for: *{query}*... (may take 20-40s)", parse_mode="Markdown")

    results = search_markets(query)
    if not results:
        await update.message.reply_text("No matching open markets found. Try fewer or different keywords.")
        return

    lines = [f"🔎 *Search results for:* {query}\n"]
    for m in results[:8]:
        ticker = m.get("ticker")
        title = m.get("title") or m.get("yes_sub_title") or ticker
        price = get_market_price(m)
        short = title[:60] + "..." if len(title) > 60 else title
        price_str = f"{price:.0%}" if price is not None else "N/A"
        lines.append(f"*{short}*")
        lines.append(f"`{ticker}`")
        lines.append(f"Price: *{price_str}*\n")

    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def review(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not tracked_alerts:
        await update.message.reply_text("No previous alerts to review yet. Run /check first.")
        return

    await update.message.reply_text(f"Reviewing {len(tracked_alerts)} previous markets...")

    lines = ["📋 *Previous Alerts Update*\n"]

    for ticker, info in list(tracked_alerts.items())[:8]:
        market = market_pool.get(ticker)
        current_price = get_market_price(market) if market else None
        entry = info["entry_price"]
        title = info["title"][:50] + "..." if len(info["title"]) > 50 else info["title"]

        st = self_test_results.get(ticker)
        if st:
            status = f"Closed — Result: {st['result'].upper()} — {'Correct' if st['correct'] else 'Wrong'}"
        elif current_price is None:
            status = "Not in pool right now"
        else:
            change = ((current_price - entry) / entry) * 100 if entry > 0 else 0
            direction = "↑" if change > 0 else "↓"
            status = f"{direction} {change:+.1f}% from entry ({entry:.0%} → {current_price:.0%})"

            if info["is_scalp"] and change < -7:
                status += "\n   ⚠️ Stop zone — consider cutting"

        lines.append(f"*{title}*")
        lines.append(f"`{ticker}`")
        lines.append(status + "\n")

    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def ideas(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Looking at current markets...")

    markets = list(market_pool.values())[:35]
    if not markets:
        markets = get_entertainment_markets()
        update_pool_from_discovery(markets)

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
        q = quality_score.get(ticker, 0)

        score = q * 6
        if is_focus:
            score += 35
        if is_new:
            score += 12
        if volume > 150:
            score += 10
        if 0.05 < price < 0.40:
            score += 18
        if market_type in ["Awards", "RT Score"]:
            score += 14

        rec = extract_specific_action(title, ticker, price)
        ideas_list.append((score, title, ticker, price, rec))

    ideas_list.sort(reverse=True)
    top = ideas_list[:6]

    if not top:
        await update.message.reply_text("No markets in pool yet. Try /check first.")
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
        "🎯 *Culture Bot v2.4*\n\n"
        "*Commands:*\n"
        "/check – Scan now\n"
        "/ideas – Ranked list with clear actions\n"
        "/search [keywords] – Find a specific bet\n"
        "/review – Update on previous alerts\n"
        "/focus [topic] – Set priority\n"
        "/watch [TICKER]\n"
        "/unwatch [TICKER]\n"
        "/watching\n"
        "/summary\n"
        "/status\n"
        "/good /bad – Feedback on recent alerts"
    )
    await update.message.reply_text(text, parse_mode="Markdown")


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    focus_display = current_focus.title() if current_focus else "None"
    msg = (
        f"✅ *Status*\n\n"
        f"Focus: *{focus_display}*\n"
        f"Watchlist: {len(watchlist)}\n"
        f"Pool size: {len(market_pool)}\n"
        f"Tracked alerts: {len(tracked_alerts)}\n"
        f"Self-tests scored: {len(self_test_results)}\n"
        f"Last check: {last_check_time.strftime('%H:%M UTC') if last_check_time else 'Never'}"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


async def manual_check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Scanning... (Discovery + Retest + Focus + Self-test)")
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
    for ticker in list(tracked_alerts.keys())[-3:]:
        quality_score[ticker] = quality_score.get(ticker, 0) + 1
    await update.message.reply_text("👍 Recorded. Recent alerts boosted.")


async def bad(update: Update, context: ContextTypes.DEFAULT_TYPE):
    recent_feedback["bad"] += 1
    for ticker in list(tracked_alerts.keys())[-3:]:
        quality_score[ticker] = quality_score.get(ticker, 0) - 1
    await update.message.reply_text("👎 Recorded. Recent alerts deprioritized.")


def main():
    if not TELEGRAM_BOT_TOKEN:
        raise ValueError("TELEGRAM_BOT_TOKEN missing")

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", start))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("check", manual_check))
    app.add_handler(CommandHandler("ideas", ideas))
    app.add_handler(CommandHandler("search", search_cmd))
    app.add_handler(CommandHandler("review", review))
    app.add_handler(CommandHandler("summary", summary))
    app.add_handler(CommandHandler("focus", focus_cmd))
    app.add_handler(CommandHandler("watch", watch_cmd))
    app.add_handler(CommandHandler("unwatch", unwatch_cmd))
    app.add_handler(CommandHandler("watching", watching_cmd))
    app.add_handler(CommandHandler("good", good))
    app.add_handler(CommandHandler("bad", bad))

    job_queue = app.job_queue
    job_queue.run_repeating(check_markets_and_alert, interval=CHECK_INTERVAL * 60, first=20)

    logger.info("Culture Bot v2.4 started")

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    app.run_polling()


if __name__ == "__main__":
    main()
