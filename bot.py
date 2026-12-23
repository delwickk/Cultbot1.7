def main():
    if not TELEGRAM_BOT_TOKEN:
        raise ValueError("TELEGRAM_BOT_TOKEN missing")

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()

    # Commands
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", start))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("check", manual_check))
    app.add_handler(CommandHandler("summary", summary))
    app.add_handler(CommandHandler("focus", focus_cmd))
    app.add_handler(CommandHandler("watch", watch_cmd))
    app.add_handler(CommandHandler("unwatch", unwatch_cmd))
    app.add_handler(CommandHandler("watching", watching_cmd))
    app.add_handler(CommandHandler("good", good))
    app.add_handler(CommandHandler("bad", bad))

    # Use the built-in JobQueue instead of APScheduler
    job_queue = app.job_queue
    job_queue.run_repeating(check_markets_and_alert, interval=CHECK_INTERVAL * 60, first=10)

    logger.info("Culture Bot started")
    app.run_polling()


if __name__ == "__main__":
    main()
