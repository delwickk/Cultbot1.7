"""
Kalshi Culture Bot
"""

import os
import asyncio
import logging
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
current_focus: str = "secret wars"
last_check_time = None
recent_feedback = {"good": 0, "bad": 0}
recent_alerts_cache: List[str] = []

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)


def get_entertainment_markets(max_series=120, max_markets=100):
    markets = []
    try:
        resp = requests.get(f"{KALSHI_BASE}/series", params={"category": "Entertainment"}, timeout=20)
        resp.raise_for_status()
        series_list = resp.json().get("series", [])[:max_series]

        for s in series_list:
            st = s.get("ticker")
            if not st:
                continue
            try:
                mr = requests.get(f"{KALSHI_BASE}/markets", params={
                    "series_ticker": st, "status": "open", "limit": 10
                }, timeout=8)
                if mr.status_code == 200:
                    markets.extend(mr.json().get("markets", []))
            except Exception:
                continue
            if len(markets) >= max_markets:
                break
        return markets[:max_markets]
    except Exception as e:
        logger.error(f"Kalshi error: {e}")
        return []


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
    history = volume_
