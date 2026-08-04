"""Optional outbound notifications (currently: Telegram).

Self-contained: nothing in bot/market/strategies/trading imports this
package. It only consumes the trade-log extension point bot/logging_
setup.py already documents -- attach a logging.Handler to
logging.getLogger(TRADE_LOGGER_NAME) -- so wiring it up (see main.py) never
touches orchestration code. Disabled by default; only activates once
TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID are present in .env (see config.py).
"""