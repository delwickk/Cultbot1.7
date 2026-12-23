"""
Kalshi Culture Bot v3.6
Looser filters for solo testing + fallback alerts
"""

import os
import json
import logging
import re
import random
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Tuple, Set
from pathlib import Path

import requests
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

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

users: Dict[str, dict] = {}
votes: Dict[str, int] = {}
closed_results: Dict[str, dict] = {}
price_history: Dict[str, List[Tuple[datetime, float]]] = {}
volume_history: Dict[str, List[Tuple[datetime, int]]] = {}
book_history: Dict[str, List[Tuple[datetime, float]]] = {}
last_alert_time: Dict[str, datetime] = {}
seen_tickers: Set[str] = set()
tracked_alerts: Dict[str, dict] = {}
market_pool: Dict[str, dict] = {}
quality_score: Dict[str, int] = {}
self_test_results: Dict[str, dict] = {}
candle_cache: Dict[str, list] = {}
ticker_titles: Dict[str, str] = {}
last_check_time = None
recent_alerts_cache: List[str] = []
discovery_offset = 0
scan_mode = "new"
MAX_POOL = 80

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)


def load_state():
    global users, votes, quality_score, self_test_results, discovery_offset, scan_mode, closed_results, ticker_titles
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
                "signals": u.get("signals", {}),
            }
        votes = data.get("votes", {})
        quality_score = data.get("quality_score", {})
        self_test_results = data.get("self_test_results", {})
        discovery_offset = int(data.get("discovery_offset", 0))
        scan_mode = data.get("scan_mode", "new")
        closed_results = data.get("closed_results", {})
        ticker_titles = data.get("ticker_titles", {})
        logger.info(f"State loaded ({len(users)} users)")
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
                "signals": u.get("signals", {}),
            }
        data = {
            "users": serial_users,
            "votes": votes,
            "quality_score": quality_score,
            "self_test_results": self_test_results,
            "discovery_offset": discovery_offset,
            "scan_mode": scan_mode,
            "closed_results": closed_results,
            "ticker_titles": ticker_titles,
        }
        STATE_FILE.write_text(json.dumps(data))
    except Exception as e:
        logger.warning(f"Save state failed: {e}")


def ensure_user(chat_id: str):
    if chat_id not in users:
        users[chat_id] = {"focus": "", "watchlist": set(), "alert_mode": "all", "signals": {}}


def is_allowed(chat_id: str) -> bool:
    return chat_id == OWNER_CHAT_ID or chat_id in users


def is_admin(chat_id: str) -> bool:
    return chat_id == OWNER_CHAT_ID


def clean_title(title: str, max_len: int = 60) -> str:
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
        return parts[-1][:12]
    if len(ticker) > 14:
        return ticker[-10:]
    return ticker


def get_buy_emoji():
    try:
        hour = datetime.now(timezone.utc).hour
        return "🥞" if hour < 12 else "🥩"
    except Exception:
        return "💹"


def confidence_badge(level: str) -> str:
    if level == "High":
        return "🍿 High"
    if level == "Medium":
        return "🥨 Medium"
    return "🍟 Low"


def trim_pool():
    try:
        if len(market_pool) > MAX_POOL:
            keys = list(market_pool.keys())
            for k in keys[:-MAX_POOL]:
                market_pool.pop(k, None)
    except Exception:
        pass


def is_media_series(series):
    try:
        title = (series.get("title") or "").lower()
        ticker = (series.get("ticker") or "").lower()
        text = f"{title} {ticker}"
        return any(k in text for k in MEDIA_KEYWORDS)
    except Exception:
        return False


def kalshi_get(path, params=None, timeout=20):
    for base in (KALSHI_BASE, KALSHI_BASE_FALLBACK):
        try:
            r = requests.get(f"{base}{path}", params=params, timeout=timeout)
            if r.status_code == 200:
                return r
        except Exception:
            continue
    return None


def get_entertainment_markets(target_markets=15, max_series=200):
    global discovery_offset
    markets = []
    try:
        resp = kalshi_get("/series", params={"category": "Entertainment"}, timeout=25)
        if not resp:
            logger.error("Series fetch failed on both bases")
            return []
        series_list = resp.json().get("series", [])
        media_series = [s for s in series_list if is_media_series(s)]
        total = len(media_series)
        if total == 0:
            return []

        offsets = []
        for i in range(4):
            offsets.append((discovery_offset + i * (total // 5)) % total)
        random.shuffle(offsets)

        for start in offsets:
            if len(markets) >= target_markets:
                break
            slice_series = media_series[start:start + max_series]
            if len(slice_series) < 40 and total > len(slice_series):
                slice_series += media_series[:40 - len(slice_series)]
            for s in slice_series:
                if len(markets) >= target_markets:
                    break
                st = s.get("ticker")
                if not st:
                    continue
                try:
                    mr = kalshi_get("/markets", params={"series_ticker": st, "status": "open", "limit": 4}, timeout=6)
                    if mr:
                        found = mr.json().get("markets", [])
                        if found:
                            markets.extend(found)
                except Exception:
                    continue

        if len(markets) < 12:
            extra_start = (discovery_offset + 300) % total
            for s in media_series[extra_start:extra_start + 60]:
                if len(markets) >= target_markets:
                    break
                st = s.get("ticker")
                if not st:
                    continue
                try:
                    mr = kalshi_get("/markets", params={"series_ticker": st, "status": "open", "limit": 3}, timeout=5)
                    if mr:
                        found = mr.json().get("markets", [])
                        if found:
                            markets.extend(found)
                except Exception:
                    continue

        discovery_offset = (discovery_offset + 70) % total
        logger.info(f"Discovery: {len(markets)} markets")
        return markets[:target_markets]
    except Exception as e:
        logger.error(f"Discovery failed: {e}")
        return []


def get_candles(ticker: str, series: str):
    if ticker in candle_cache:
        return candle_cache[ticker]
    try:
        now = int(datetime.now(timezone.utc).timestamp())
        start = now - 86400 * 2
        r = kalshi_get(f"/series/{series}/markets/{ticker}/candlesticks", params={"start_ts": start, "end_ts": now, "period_interval": 60}, timeout=8)
        if r:
            candles = r.json().get("candlesticks", [])
            candle_cache[ticker] = candles[-12:]
            return candle_cache[ticker]
    except Exception:
        pass
    return []


def get_orderbook_note(ticker: str):
    try:
        r = kalshi_get(f"/markets/{ticker}/orderbook", params={"depth": 3}, timeout=5)
        if not r:
            return None
        book = r.json().get("orderbook_fp", {})
        yes_bids = book.get("yes_dollars", [])
        if not yes_bids:
            return "thin"
        best = yes_bids[-1]
        size = float(best[1]) if len(best) > 1 else 0
        now = datetime.now(timezone.utc)
        if ticker not in book_history:
            book_history[ticker] = []
        book_history[ticker].append((now, size))
        book_history[ticker] = [(t, s) for t, s in book_history[ticker] if now - t < timedelta(hours=6)]
        return "decent" if size >= 50 else "thin"
    except Exception:
        return None


def search_markets(query: str, limit=8):
    results = []
    q_words = [w for w in query.lower().split() if len(w) > 2]
    if not q_words:
        return results
    try:
        resp = kalshi_get("/series", params={"category": "Entertainment"}, timeout=20)
        if not resp:
            return results
        series_list = resp.json().get("series", [])
        media_series = [s for s in series_list if is_media_series(s)][:350]
        for s in media_series:
            if len(results) >= limit:
                break
            st = s.get("ticker")
            if not st:
                continue
            try:
                mr = kalshi_get("/markets", params={"series_ticker": st, "status": "open", "limit": 4}, timeout=5)
                if not mr:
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
    try:
        for m in markets:
            ticker = m.get("ticker")
            if ticker:
                m["_series"] = m.get("series_ticker")
                market_pool[ticker] = m
                title = m.get("title") or m.get("yes_sub_title") or ticker
                ticker_titles[ticker] = clean_title(title)
        trim_pool()
    except Exception:
        pass


def retest_pool():
    if not market_pool:
        return
    for ticker in list(market_pool.keys())[:12]:
        try:
            info = market_pool.get(ticker, {})
            series = info.get("_series") or info.get("series_ticker")
            if not series:
                continue
            mr = kalshi_get("/markets", params={"series_ticker": series, "status": "open", "limit": 5}, timeout=5)
            if mr:
                for m in mr.json().get("markets", []):
                    if m.get("ticker") == ticker:
                        m["_series"] = series
                        market_pool[ticker] = m
                        title = m.get("title") or m.get("yes_sub_title") or ticker
                        ticker_titles[ticker] = clean_title(title)
                        break
        except Exception:
            continue


def run_self_test():
    if not tracked_alerts:
        return
    tested = 0
    now = datetime.now(timezone.utc)
    for ticker, info in list(tracked_alerts.items())[:8]:
        if ticker in self_test_results:
            continue
        try:
            series = market_pool.get(ticker, {}).get("_series")
            if not series:
                continue
            for status in ["closed", "settled"]:
                mr = kalshi_get("/markets", params={"series_ticker": series, "status": status, "limit": 6}, timeout=5)
                if not mr:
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
                        closed_results[ticker] = {
                            "title": info.get("title", ticker),
                            "correct": correct,
                            "closed_at": now.isoformat(),
                        }
                        tested += 1
                        break
                if ticker in self_test_results:
                    break
        except Exception:
            continue
    cutoff = now - timedelta(days=4)
    to_drop = []
    for t, info in closed_results.items():
        try:
            closed_at = datetime.fromisoformat(info.get("closed_at", now.isoformat()))
            if closed_at < cutoff:
                to_drop.append(t)
        except Exception:
            continue
    for t in to_drop:
        closed_results.pop(t, None)
    if tested or to_drop:
        save_state()


def get_self_test_record():
    try:
        if not self_test_results:
            return "No scored results yet"
        correct = sum(1 for r in self_test_results.values() if r.get("correct"))
        total = len(self_test_results)
        pct = int((correct / total) * 100) if total else 0
        return f"{correct}/{total} correct ({pct}%)"
    except Exception:
        return "Unavailable"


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
        r = requests.get(
            "https://www.omdbapi.com/",
            params={"apikey": OMDB_API_KEY, "t": query, "type": "movie"},
            timeout=8
        )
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
    try:
        history = price_history.get(ticker, [])
        now = datetime.now(timezone.utc)
        results = {"1h": None, "4h": None}
        for label, hours in [("1h", 1), ("4h", 4)]:
            relevant = [p for t, p in history if now - t <= timedelta(hours=hours)]
            if relevant and relevant[0] > 0:
                results[label] = ((current_price - relevant[0]) / relevant[0]) * 100
        return results
    except Exception:
        return {"1h": None, "4h": None}


def get_volume_trend(ticker, current_volume):
    try:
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
    except Exception:
        return "flat"


def detect_market_type(title, ticker):
    try:
        text = f"{title} {ticker}".lower()
        if any(x in text for x in ["rotten tomatoes", "rt score", "tomatometer"]):
            return "RT Score"
        if any(x in text for x in ["oscar", "academy", "best actor", "best actress", "best picture", "critics"]):
            return "Awards"
        if any(x in text for x in ["release", "premiere"]):
            return "Release"
        return "Other"
    except Exception:
        return "Other"


def is_focus_match(title, ticker, focus: str):
    try:
        if not focus:
            return False
        text = f"{title} {ticker}".lower()
        return all(word in text for word in focus.lower().split())
    except Exception:
        return False


def is_good_buy_price(price, is_focus, is_watched, market_type):
    try:
        if is_focus or is_watched:
            return price <= 0.35
        if market_type in ["Awards", "RT Score"]:
            return price <= 0.30
        return price <= 0.25
    except Exception:
        return False


def extract_specific_action(title, ticker, price, is_scalp=False, is_good_entry=False):
    try:
        text = f"{title} {ticker}".lower()
        pct = int(price * 100)
        score_match = re.search(r'(\d{2,3})\s*%?', text)
        if score_match and any(w in text for w in ["score", "rotten", "rt", "tomatometer", "metacritic"]):
            threshold = score_match.group(1)
            if price <= 0.40:
                return f"YES — bet score reaches {threshold}%+ (under {pct + 3}%)"
            else:
                return f"NO — {threshold}% already priced high"
        if is_scalp:
            entry = pct + 2
            cash_out_low = entry + 5
            cash_out_high = entry + 9
            stop = max(4, entry - 6)
            return (
                f"YES Scalp — Entry under {entry}%\n"
                f"   Cash out: {cash_out_low}–{cash_out_high}%\n"
                f"   Stop: cut under {stop}%"
            )
        if is_good_entry or price <= 0.25:
            return f"YES under {pct + 3}%"
        elif price >= 0.55:
            return f"NO — price too high ({pct}%)"
        else:
            return f"Watch ({pct}%)"
    except Exception:
        return "Skip for now"


def simple_recommendation(title, price):
    if price is None:
        return "No price data"
    pct = int(price * 100)
    if price <= 0.25:
        return f"YES under {pct + 3}%"
    if price <= 0.40:
        return f"YES under {pct + 4}% (watch)"
    if price >= 0.60:
        return f"NO — price too high ({pct}%)"
    if price >= 0.50:
        return f"NO above {pct - 3}%"
    return f"Watch ({pct}%)"


def detailed_recommendation(ticker, title, price, moves=None, reviews=None, vol_trend="flat", book_note=None):
    if price is None:
        return "No price data available."
    reasons = []
    action = extract_specific_action(title, ticker, price)
    pct = int(price * 100)
    if price <= 0.25:
        reasons.append(f"Price is low at {pct}%")
    elif price >= 0.55:
        reasons.append(f"Price is high at {pct}%")
    else:
        reasons.append(f"Price is mid-range at {pct}%")
    if moves:
        m1 = moves.get("1h")
        if m1 is not None and abs(m1) >= 4:
            reasons.append(f"Recent move: {m1:+.1f}% in 1h")
    if reviews and "rt" in reviews:
        reasons.append(f"Reviews: RT {reviews['rt']}")
    if vol_trend == "rising":
        reasons.append("Volume is rising")
    if book_note:
        reasons.append(f"Book looks {book_note}")
    if not reasons:
        reasons.append("Limited data")
    lines = [
        f"*{clean_title(title)}*",
        f"Price: *{pct}%*",
        f"→ *{action}*",
        "Why: " + " • ".join(reasons),
        f"`{short_ticker(ticker)}`",
        "_Not financial advice._"
    ]
    return "\n".join(lines)


def make_recommendation(ticker, title, price, moves, reviews, volume, oi, vol_trend, is_watched, is_new, is_focus, market_type, vote_boost=0, book_note=None):
    try:
        score = vote_boost
        reasons = []
        signals = 0
        label = None
        confidence = "Medium"
        is_buy = False
        is_scalp = False
        is_good_entry = False

        q = quality_score.get(ticker, 0)
        if q > 0:
            score += q * 6
            reasons.append("Prior calls scored well")
            signals += 1
        elif q < 0:
            score += q * 4

        move_1h = moves.get("1h")
        move_4h = moves.get("4h")
        strong_th = 5.0 if (is_focus or is_watched) else 7.0
        normal_th = 3.5 if (is_focus or is_watched) else 5.0

        if move_1h is not None:
            abs_move = abs(move_1h)
            if abs_move >= strong_th:
                label = "Strong Scalp"
                is_scalp = True
                score += 50
                confidence = "High"
                reasons.append(f"Sharp {abs_move:.1f}% move in 1h")
                signals += 1
            elif abs_move >= normal_th:
                label = "Scalp"
                is_scalp = True
                score += 28
                reasons.append(f"{abs_move:.1f}% move in 1h")
                signals += 1

        if move_4h is not None and abs(move_4h) >= 8:
            score += 10
            reasons.append(f"{move_4h:+.1f}% over 4h")
            signals += 1

        if reviews and "rt" in reviews:
            try:
                rt = int(reviews["rt"].replace("%", ""))
                if rt >= 75 and price < 0.50:
                    label = "Hold"
                    score += 40
                    confidence = "High"
                    reasons.append(f"Strong reviews (RT {rt}%)")
                    signals += 1
                elif rt >= 65 and price < 0.45:
                    if label is None:
                        label = "Hold"
                    score += 22
                    reasons.append(f"Solid reviews (RT {rt}%)")
                    signals += 1
                elif rt <= 40 and price > 0.55:
                    label = "Fade"
                    score += 30
                    confidence = "High"
                    reasons.append(f"Weak reviews (RT {rt}%)")
                    signals += 1
            except Exception:
                pass

        if is_good_buy_price(price, is_focus, is_watched, market_type):
            is_good_entry = True
            is_buy = True
            score += 22
            if label is None:
                label = "Good Entry"
            reasons.append(f"Price at {price:.0%} is low")
            signals += 1

        if is_focus:
            score += 20
            reasons.append("Matches focus")
            signals += 1
        if is_watched:
            score += 15
            reasons.append("Pinned")
            signals += 1
        if vol_trend == "rising":
            score += 10
            reasons.append("Volume rising")
            signals += 1
        if oi > 5000:
            score += 6
            reasons.append("Decent open interest")
        if vote_boost > 0:
            reasons.append(f"Voted up ({votes.get(ticker, 0)} votes)")
            signals += 1
        if book_note == "decent":
            score += 5
            reasons.append("Decent book size")
        elif book_note == "thin":
            reasons.append("Thin book")

        if is_new and not reasons:
            reasons.append("Newly listed")
            signals += 1

        # Looser: allow single strong signal or low price
        if signals < 1 and not is_focus and not is_watched and price > 0.30:
            return None, 0, False, None

        if score >= 55:
            confidence = "High"
        elif score >= 25:
            confidence = "Medium"
        else:
            confidence = "Low"

        action = extract_specific_action(title, ticker, price, is_scalp=is_scalp, is_good_entry=is_good_entry)

        # Much looser volume gate
        if volume < 5 and not is_focus and not is_watched and q <= 0 and vote_boost == 0 and price > 0.35:
            return None, 0, False, None
        if score < 8 and not is_focus and not is_watched and vote_boost == 0 and price > 0.30:
            return None, 0, False, None

        nice_title = clean_title(title)
        lines = [f"*{nice_title}*", f"Price: *{price:.0%}*"]
        move_parts = []
        if move_1h is not None:
            move_parts.append(f"1h {move_1h:+.1f}%")
        if move_4h is not None:
            move_parts.append(f"4h {move_4h:+.1f}%")
        if move_parts:
            lines.append(" • ".join(move_parts))
        if reviews and "rt" in reviews:
            lines.append(f"RT: {reviews['rt']}")
        if book_note:
            lines.append(f"Book: {book_note}")
        tags = []
        if is_focus:
            tags.append("Focus")
        if is_watched:
            tags.append("📍")
        if is_new:
            tags.append("New")
        if market_type != "Other":
            tags.append(market_type)
        tags.append(confidence_badge(confidence))
        if tags:
            lines.append(" | ".join(tags))
        lines.append(f"\n→ *{action}*")
        lines.append(f"Signals agreed: {signals}")
        if reasons:
            lines.append("Why: " + " • ".join(reasons))
        lines.append(f"\n`{short_ticker(ticker)}`")
        lines.append("_Not financial advice._")
        return "\n".join(lines), score, is_buy, action
    except Exception as e:
        logger.warning(f"Recommendation failed: {e}")
        return None, 0, False, None


def should_alert_user(user_data: dict, ticker: str, title: str, price: float, is_focus_match_flag: bool) -> bool:
    mode = user_data.get("alert_mode", "all")
    watchlist = user_data.get("watchlist", set())
    signals = user_data.get("signals", {})
    if ticker in signals:
        target = signals[ticker]
        return price <= target
    if mode == "all":
        return True
    if mode == "watchlist":
        return ticker in watchlist
    if mode == "focus":
        return is_focus_match_flag
    return True


async def check_markets_and_alert(context: ContextTypes.DEFAULT_TYPE = None):
    global last_check_time, recent_alerts_cache, scan_mode
    logger.info(f"=== Check (mode: {scan_mode}, pool: {len(market_pool)}) ===")

    try:
        if len(market_pool) < 5:
            logger.info("Pool low — running discovery")
            new_markets = get_entertainment_markets(target_markets=20)
            update_pool_from_discovery(new_markets)
            logger.info(f"After discovery pool: {len(market_pool)}")
            scan_mode = "recheck"
        elif scan_mode == "new":
            new_markets = get_entertainment_markets()
            update_pool_from_discovery(new_markets)
            scan_mode = "recheck"
        else:
            retest_pool()
            scan_mode = "new"

        if len(market_pool) < 2:
            logger.info("Still empty — second discovery attempt")
            extra = get_entertainment_markets(target_markets=25)
            update_pool_from_discovery(extra)
            logger.info(f"Second attempt pool: {len(market_pool)}")

        save_state()
        run_self_test()

        all_markets = list(market_pool.values())
        logger.info(f"Checking {len(all_markets)} markets in pool")
        candidates = []
        now = datetime.now(timezone.utc)

        for m in all_markets[:40]:
            try:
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

                cooldown = 25 if any(ticker in u.get("watchlist", set()) or ticker in u.get("signals", {}) for u in users.values()) else 50
                if ticker in last_alert_time and now - last_alert_time[ticker] < timedelta(minutes=cooldown):
                    continue

                moves = get_moves(ticker, price)
                vol_trend = get_volume_trend(ticker, volume)
                market_type = detect_market_type(title, ticker)
                reviews = get_review_scores(title) if is_new or (moves.get("1h") and abs(moves["1h"]) >= 4) else None
                book_note = get_orderbook_note(ticker) if random.random() < 0.25 else None
                vote_boost = votes.get(ticker, 0) * 3

                result = make_recommendation(
                    ticker, title, price, moves, reviews, volume, oi, vol_trend,
                    False, is_new, False, market_type, vote_boost=vote_boost, book_note=book_note
                )
                if result[0] is None:
                    continue
                msg, score, is_buy, action = result
                candidates.append((score, ticker, msg, is_buy, title, price))
            except Exception as e:
                logger.warning(f"Loop error: {e}")
                continue

        candidates.sort(reverse=True)
        top = candidates[:4]
        last_check_time = now
        recent_alerts_cache = [c[2] for c in top]

        # Fallback: if nothing passed, still surface the cheapest markets
        if not top and all_markets:
            fallback = []
            for m in all_markets[:20]:
                ticker = m.get("ticker")
                title = m.get("title") or m.get("yes_sub_title") or ticker
                price = get_market_price(m)
                if ticker and price is not None and price <= 0.45:
                    action = extract_specific_action(title, ticker, price, is_good_entry=(price <= 0.28))
                    msg = f"*{clean_title(title)}*\nPrice: *{price:.0%}*\n→ *{action}*\n`{short_ticker(ticker)}`\n_Not financial advice._"
                    fallback.append((price, ticker, msg, True, title, price))
            fallback.sort()
            top = [(1, t, msg, True, title, price) for _, t, msg, _, title, price in fallback[:3]]

        if top and context and context.bot:
            buy_emoji = get_buy_emoji()
            for score, ticker, msg, is_buy, title, price in top:
                tracked_alerts[ticker] = {
                    "title": title,
                    "entry_price": price,
                    "is_scalp": "Scalp" in (msg or ""),
                    "alert_time": now
                }
                header = f"{buy_emoji} *BUY ALERT* {buy_emoji}\n\n" if is_buy else "🔔\n\n"

                for cid, udata in list(users.items()):
                    try:
                        is_f = is_focus_match(title, ticker, udata.get("focus", ""))
                        if should_alert_user(udata, ticker, title, price, is_f):
                            await context.bot.send_message(
                                chat_id=cid,
                                text=header + msg,
                                parse_mode="Markdown",
                                disable_web_page_preview=True
                            )
                    except Exception as e:
                        logger.warning(f"Send to {cid} failed: {e}")
                last_alert_time[ticker] = now
            logger.info(f"Sent {len(top)} alerts")
        else:
            logger.info(f"No alerts. Pool size: {len(market_pool)}")
    except Exception as e:
        logger.error(f"Check failed: {e}")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        await update.message.reply_text("You don’t have access yet. Ask the admin to add you.")
        return
    ensure_user(cid)
    text = (
        "🔔 *Culture Bot*\n\n"
        "/search [keywords] — detailed YES/NO rec\n"
        "/pin [keywords] — pin a real market\n"
        "/watching — your pins\n"
        "/clearwatch — clear watchlist\n"
        "/alerts all|watchlist|focus\n"
        "/check — scan now\n"
        "/help — more commands"
    )
    await update.message.reply_text(text, parse_mode="Markdown")


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    text = (
        "*Commands*\n\n"
        "/search [keywords] — full YES/NO rec\n"
        "/pin [keywords] — pin real market\n"
        "/unpin [TICKER]\n"
        "/watching — simple YES/NO on pins\n"
        "/clearwatch — clear all pins\n"
        "/focus [topic]\n"
        "/alerts all|watchlist|focus\n"
        "/signal TICKER under 25\n"
        "/vote TICKER\n"
        "/votes\n"
        "/results\n"
        "/review\n"
        "/ideas\n"
        "/status\n"
        "/good /bad"
    )
    await update.message.reply_text(text, parse_mode="Markdown")


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    ensure_user(cid)
    udata = users.get(cid, {})
    mode_label = "New" if scan_mode == "new" else "Recheck"
    msg = (
        f"💰 *Status*\n\n"
        f"Next mode: *{mode_label}*\n"
        f"Your focus: *{udata.get('focus') or 'None'}*\n"
        f"Your alert mode: *{udata.get('alert_mode', 'all')}*\n"
        f"Your pins: {len(udata.get('watchlist', []))}\n"
        f"Pool size: {len(market_pool)}\n"
        f"Users: {len(users)}\n"
        f"Self-test: {get_self_test_record()}\n"
        f"Order-book snapshots: on\n"
        f"Last check: {last_check_time.strftime('%H:%M UTC') if last_check_time else 'Never'}\n\n"
        f"_Full redeploy clears saved state._"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


async def manual_check(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    mode_label = "New" if scan_mode == "new" else "Recheck"
    await update.message.reply_text(f"Scanning... ({mode_label})")
    await check_markets_and_alert(context)
    await update.message.reply_text(f"Scan finished. Pool: {len(market_pool)}")


async def search_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    if not context.args:
        await update.message.reply_text("Usage: /search Mark Ruffalo Doomsday")
        return
    query = " ".join(context.args)
    await update.message.reply_text(f"🕊️ Searching: *{query}*...", parse_mode="Markdown")
    results = search_markets(query)
    if not results:
        await update.message.reply_text("No matches. Try a shorter keyword.")
        return
    lines = [f"🕊️ *Results for:* {query}\n"]
    for m in results[:4]:
        ticker = m.get("ticker")
        title = m.get("title") or m.get("yes_sub_title") or ticker
        price = get_market_price(m)
        moves = get_moves(ticker, price) if price else {}
        reviews = get_review_scores(title)
        book_note = get_orderbook_note(ticker)
        detail = detailed_recommendation(ticker, title, price, moves, reviews, "flat", book_note)
        lines.append(detail + f"\nPin: /pin {ticker}\n")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def ideas(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    await update.message.reply_text("Looking...")
    markets = list(market_pool.values())[:25]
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
        v = votes.get(ticker, 0)
        score = v * 8
        if 0.05 < price < 0.40:
            score += 12
        rec = simple_recommendation(title, price)
        ideas_list.append((score, title, ticker, price, rec, v))
    ideas_list.sort(reverse=True)
    top = ideas_list[:5]
    if not top:
        await update.message.reply_text("No markets yet. Try /check.")
        return
    lines = ["💡 *Ideas*\n"]
    for i, (_, title, ticker, price, rec, v) in enumerate(top, 1):
        nice = clean_title(title, 50)
        vote_str = f" ({v} votes)" if v else ""
        lines.append(f"{i}. *{nice}*{vote_str}\n   Price: *{price:.0%}*\n   → *{rec}*\n   `{short_ticker(ticker)}`\n")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def review(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    if not tracked_alerts and not closed_results:
        await update.message.reply_text("No previous alerts. Run /check first.")
        return
    lines = ["📋 *Previous Alerts*\n"]
    for ticker, info in list(tracked_alerts.items())[:5]:
        market = market_pool.get(ticker)
        current = get_market_price(market) if market else None
        entry = info["entry_price"]
        title = clean_title(info["title"], 48)
        if current is None:
            status = "Not in pool"
        else:
            chg = ((current - entry) / entry) * 100 if entry > 0 else 0
            status = f"{chg:+.1f}% from entry"
        lines.append(f"*{title}*\n{status}\n`{short_ticker(ticker)}`\n")
    if closed_results:
        lines.append("\n*Recent Closed*\n")
        for ticker, info in list(closed_results.items())[:4]:
            label = "💰 WON" if info.get("correct") else "🪦 LOST"
            title = clean_title(info.get("title", ticker), 42)
            lines.append(f"{label} — {title}\n`{short_ticker(ticker)}`\n")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def results_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    if not closed_results:
        await update.message.reply_text("No closed results yet.")
        return
    lines = [f"📋 *Recent Results*\n{get_self_test_record()}\n"]
    for ticker, info in list(closed_results.items())[:8]:
        label = "💰 WON" if info.get("correct") else "🪦 LOST"
        title = clean_title(info.get("title", ticker), 48)
        lines.append(f"{label}\n*{title}*\n`{short_ticker(ticker)}`\n")
    lines.append("\n_Shown for 4 days after close._")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def focus_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    ensure_user(cid)
    if not context.args:
        current = users[cid].get("focus") or "None"
        await update.message.reply_text(f"Your focus: *{current}*\n`/focus Secret Wars` or `/focus clear`", parse_mode="Markdown")
        return
    query = " ".join(context.args).strip().lower()
    if query in ["clear", "none", "off"]:
        users[cid]["focus"] = ""
        await update.message.reply_text("Focus cleared.")
    else:
        users[cid]["focus"] = query
        await update.message.reply_text(f"Focus set to: *{query.title()}*", parse_mode="Markdown")
    save_state()


async def pin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    ensure_user(cid)
    if not context.args:
        await update.message.reply_text("Usage: /pin mark ruffalo doomsday")
        return

    raw = " ".join(context.args).strip()
    await update.message.reply_text(f"Looking for: *{raw}*...", parse_mode="Markdown")
    results = search_markets(raw, limit=5)
    if not results:
        await update.message.reply_text("No matching open markets. Nothing was pinned.")
        return

    m = results[0]
    ticker = m.get("ticker")
    title = m.get("title") or m.get("yes_sub_title") or ticker
    price = get_market_price(m)
    users[cid]["watchlist"].add(ticker)
    ticker_titles[ticker] = clean_title(title)
    save_state()

    simple = simple_recommendation(title, price)
    lines = [
        f"📍 Pinned *{clean_title(title)}*",
        f"Price: *{price:.0%}*" if price else "Price: N/A",
        f"→ *{simple}*",
        f"`{short_ticker(ticker)}`"
    ]
    if len(results) > 1:
        lines.append("\nOther matches:")
        for other in results[1:3]:
            ot = other.get("ticker")
            otitle = other.get("title") or other.get("yes_sub_title") or ot
            lines.append(f"• {clean_title(otitle, 40)}\n  /pin {ot}")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def unpin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    ensure_user(cid)
    if not context.args:
        await update.message.reply_text("Usage: /unpin TICKER")
        return
    ticker = context.args[0].upper()
    users[cid]["watchlist"].discard(ticker)
    save_state()
    await update.message.reply_text(f"Unpinned `{short_ticker(ticker)}`", parse_mode="Markdown")


async def clearwatch_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    ensure_user(cid)
    users[cid]["watchlist"] = set()
    save_state()
    await update.message.reply_text("📍 Watchlist cleared.")


async def watching_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    ensure_user(cid)
    wl = users[cid].get("watchlist", set())
    signals = users[cid].get("signals", {})
    if not wl and not signals:
        await update.message.reply_text("Nothing pinned yet. Use /pin [keywords].")
        return
    lines = []
    if wl:
        lines.append("📍 *Watchlist*\n")
        for t in sorted(wl):
            nice = ticker_titles.get(t, t)
            market = market_pool.get(t)
            price = get_market_price(market) if market else None
            simple = simple_recommendation(nice, price)
            price_str = f"{price:.0%}" if price else "N/A"
            lines.append(f"• *{nice}*\n  Price: *{price_str}*\n  → *{simple}*\n  `{short_ticker(t)}`")
        lines.append("")
    if signals:
        lines.append("📌 *Signals*\n")
        for t, p in signals.items():
            nice = ticker_titles.get(t, t)
            lines.append(f"• *{nice}* — under {int(p*100)}%\n  `{short_ticker(t)}`")
    lines.append("\n`/clearwatch` to clear all pins")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def alerts_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    ensure_user(cid)
    if not context.args or context.args[0].lower() not in ["all", "watchlist", "focus"]:
        current = users[cid].get("alert_mode", "all")
        await update.message.reply_text(
            f"Your mode: *{current}*\n`/alerts all` | `/alerts watchlist` | `/alerts focus`",
            parse_mode="Markdown"
        )
        return
    mode = context.args[0].lower()
    users[cid]["alert_mode"] = mode
    save_state()
    await update.message.reply_text(f"Alert mode set to: *{mode}*", parse_mode="Markdown")


async def signal_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    ensure_user(cid)
    if len(context.args) < 3 or context.args[1].lower() != "under":
        await update.message.reply_text("Usage: /signal TICKER under 25")
        return
    ticker = context.args[0].upper()
    try:
        price = int(context.args[2]) / 100
    except Exception:
        await update.message.reply_text("Price must be a number, e.g. 25")
        return
    users[cid]["signals"][ticker] = price
    save_state()
    nice = ticker_titles.get(ticker, ticker)
    await update.message.reply_text(f"📌 Signal set: *{nice}* under {int(price*100)}%\n`{short_ticker(ticker)}`", parse_mode="Markdown")


async def vote_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    if not context.args:
        await update.message.reply_text("Usage: /vote TICKER")
        return
    ticker = context.args[0].upper()
    votes[ticker] = votes.get(ticker, 0) + 1
    save_state()
    await update.message.reply_text(f"Voted for `{short_ticker(ticker)}` (now {votes[ticker]} votes)", parse_mode="Markdown")


async def votes_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    if not votes:
        await update.message.reply_text("No votes yet.")
        return
    top = sorted(votes.items(), key=lambda x: -x[1])[:10]
    lines = ["🎰 *Leaderboard*\n"]
    for i, (t, v) in enumerate(top, 1):
        nice = ticker_titles.get(t, t)
        lines.append(f"{i}. *{nice}* — {v} votes\n   `{short_ticker(t)}`")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def good(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    for ticker in list(tracked_alerts.keys())[-3:]:
        quality_score[ticker] = quality_score.get(ticker, 0) + 1
    save_state()
    await update.message.reply_text("💰 Recorded.")


async def bad(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_allowed(cid):
        return
    for ticker in list(tracked_alerts.keys())[-3:]:
        quality_score[ticker] = quality_score.get(ticker, 0) - 1
    save_state()
    await update.message.reply_text("🪦 Recorded.")


async def adduser_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_admin(cid):
        await update.message.reply_text("Admin only.")
        return
    if not context.args:
        await update.message.reply_text("Usage: /adduser CHAT_ID")
        return
    new_id = context.args[0]
    ensure_user(new_id)
    save_state()
    await update.message.reply_text(f"Added user `{new_id}`", parse_mode="Markdown")


async def removeuser_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_admin(cid):
        await update.message.reply_text("Admin only.")
        return
    if not context.args:
        await update.message.reply_text("Usage: /removeuser CHAT_ID")
        return
    rid = context.args[0]
    users.pop(rid, None)
    save_state()
    await update.message.reply_text(f"Removed `{rid}`", parse_mode="Markdown")


async def users_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = str(update.effective_chat.id)
    if not is_admin(cid):
        await update.message.reply_text("Admin only.")
        return
    if not users:
        await update.message.reply_text("No users yet.")
        return
    lines = ["👥 *Users*\n"]
    for uid in users:
        lines.append(f"`{uid}`")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


def main():
    if not TELEGRAM_BOT_TOKEN:
        raise ValueError("TELEGRAM_BOT_TOKEN missing")
    if not OWNER_CHAT_ID:
        raise ValueError("TELEGRAM_CHAT_ID missing")

    load_state()
    ensure_user(OWNER_CHAT_ID)

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("check", manual_check))
    app.add_handler(CommandHandler("ideas", ideas))
    app.add_handler(CommandHandler("search", search_cmd))
    app.add_handler(CommandHandler("review", review))
    app.add_handler(CommandHandler("results", results_cmd))
    app.add_handler(CommandHandler("focus", focus_cmd))
    app.add_handler(CommandHandler("pin", pin_cmd))
    app.add_handler(CommandHandler("unpin", unpin_cmd))
    app.add_handler(CommandHandler("watching", watching_cmd))
    app.add_handler(CommandHandler("clearwatch", clearwatch_cmd))
    app.add_handler(CommandHandler("alerts", alerts_cmd))
    app.add_handler(CommandHandler("signal", signal_cmd))
    app.add_handler(CommandHandler("vote", vote_cmd))
    app.add_handler(CommandHandler("votes", votes_cmd))
    app.add_handler(CommandHandler("good", good))
    app.add_handler(CommandHandler("bad", bad))
    app.add_handler(CommandHandler("adduser", adduser_cmd))
    app.add_handler(CommandHandler("removeuser", removeuser_cmd))
    app.add_handler(CommandHandler("users", users_cmd))

    job_queue = app.job_queue
    job_queue.run_repeating(check_markets_and_alert, interval=CHECK_INTERVAL * 60, first=30)

    logger.info("Culture Bot v3.6 started")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
