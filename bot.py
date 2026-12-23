"""
Kalshi Culture Bot - Clearer ideas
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
                mr = requests.get(f"{KALSHI_
