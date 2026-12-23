async def check_markets_and_alert(context: ContextTypes.DEFAULT_TYPE = None):
    global last_check_time, recent_alerts_cache, scan_mode
    logger.info(f"=== Check (mode: {scan_mode}) ===")

    try:
        # Always try a fresh discovery if pool is small
        if len(market_pool) < 8 or scan_mode == "new":
            new_markets = get_entertainment_markets()
            update_pool_from_discovery(new_markets)
            scan_mode = "recheck"
            logger.info(f"Discovery added markets. Pool now: {len(market_pool)}")
        else:
            retest_pool()
            scan_mode = "new"

        # If still empty, force one more discovery
        if len(market_pool) < 3:
            logger.info("Pool still low — forcing another discovery")
            extra = get_entertainment_markets(target_markets=20)
            update_pool_from_discovery(extra)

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

                cooldown = 35 if any(ticker in u.get("watchlist", set()) or ticker in u.get("signals", {}) for u in users.values()) else 70
                if ticker in last_alert_time and now - last_alert_time[ticker] < timedelta(minutes=cooldown):
                    continue

                moves = get_moves(ticker, price)
                vol_trend = get_volume_trend(ticker, volume)
                market_type = detect_market_type(title, ticker)
                reviews = get_review_scores(title) if is_new or (moves.get("1h") and abs(moves["1h"]) >= 5) else None
                book_note = get_orderbook_note(ticker) if random.random() < 0.3 else None
                vote_boost = votes.get(ticker, 0) * 4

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
        top = candidates[:3]
        last_check_time = now
        recent_alerts_cache = [c[2] for c in top]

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
