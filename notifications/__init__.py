"""Optional outbound notifications (currently: Telegram).

Self-contained: nothing in bot/market/strategies/trading imports this
package. Win/loss notifications come from polling trade_history.jsonl
(see ledger_watcher.py), the same file bot/settlement.py and trading/
pending_resolution.py already write, unchanged; the paper-mode alert
attaches to the trade-log logger's existing subscriber extension point
(see handler.py). Wiring it up (see main.py) never touches orchestration
code. Disabled by default; only activates once configs/telegram_config.py
::DEFAULT_TELEGRAM_SETTINGS.enabled is True and its bot_token/chat_id are
set (see config.py and ui/tabs/risk_tab.py for the UI toggle).
"""