"""Russian UI text.

Every user-facing string literal in ui/ is wrapped with t("English text",
**kwargs) at its call site. t() looks the English text up here and returns
the Russian translation (falling back to the English original if a string
was missed), formatting in any dynamic values via str.format().

This only translates strings ui/ itself generates. It does not and cannot
translate error text that originates from the core system (e.g. a
ValueError message raised inside trading/risk_rules.py's __post_init__) --
that would mean either touching those files (out of scope) or maintaining
a second, open-ended translation table for arbitrary exception text. Those
messages pass through in English, embedded inside an otherwise-translated
sentence.
"""

from __future__ import annotations

RU: dict[str, str] = {
    # --- shared across tabs ---
    "Save": "Сохранить",
    "Reload from file": "Загрузить из файла",
    "Cancel": "Отмена",
    "OK": "ОК",
    "Enabled": "Включено",
    "Could not write file: {exc}": "Не удалось записать файл: {exc}",
    "Saved {time}": "Сохранено {time}",
    "{field}: {value!r} is not a valid number": "{field}: {value!r} — не является допустимым числом",
    "{field}: {value!r} is not a whole number": "{field}: {value!r} — не является целым числом",
    "Add window...": "Добавить окно...",
    "Edit selected...": "Изменить выбранное...",
    "Remove selected": "Удалить выбранное",

    # --- strategy tab ---
    "Threshold up": "Порог роста",
    "Threshold down": "Порог падения",
    "Min stake value": "Мин. цена ставки",
    "Max stake value": "Макс. цена ставки",
    "Trade amount (USD)": "Сумма сделки (USD)",
    "Buy slippage": "Проскальзывание цены покупки",
    "Price difference slippage": "Проскальзывание разницы цен",
    "Could not load {path}: {exc}": "Не удалось загрузить {path}: {exc}",
    "Streak length": "Длина серии",
    "Start trade amount (USD)": "Начальная сумма сделки (USD)",
    "Bet percent (0-1)": "Процент ставки (0-1)",
    "Max doublings": "Макс. удвоений",
    "Doubling multiplier": "Множитель удвоения",
    "Entry threshold": "Порог входа",
    "Take profit offset": "Смещение тейк-профита",
    "Stop loss offset": "Смещение стоп-лосса",
    "Peek window start (MM:SS, elapsed)": "Начало окна наблюдения (ММ:СС, прошедшее)",
    "Peek window end (MM:SS, elapsed)": "Конец окна наблюдения (ММ:СС, прошедшее)",

    # --- risk tab ---
    "Min wallet balance (USD, blank = off)": "Мин. баланс кошелька (USD, пусто = выкл)",
    "Max wallet balance (USD, blank = off)": "Макс. баланс кошелька (USD, пусто = выкл)",
    "Max consecutive losses (blank = off)": "Макс. серия убытков подряд (пусто = выкл)",
    "Could not load configs/risk_config.py: {exc}": "Не удалось загрузить configs/risk_config.py: {exc}",
    "Min wallet balance": "Мин. баланс кошелька",
    "Max wallet balance": "Макс. баланс кошелька",
    "Max consecutive losses": "Макс. серия убытков подряд",
    "Trading limits": "Торговые ограничения",
    "Max trades per session": "Макс. сделок за сессию",
    "Max live trade (USD)": "Макс. сумма реальной сделки (USD)",
    "Could not load configs/trading_config.py: {exc}": (
        "Не удалось загрузить configs/trading_config.py: {exc}"
    ),
    "Telegram notifications": "Уведомления в Telegram",
    "Send Telegram notifications": "Отправлять уведомления в Telegram",
    "Could not load configs/telegram_config.py: {exc}": (
        "Не удалось загрузить configs/telegram_config.py: {exc}"
    ),

    # --- schedule tab ---
    "Weekly": "Еженедельно",
    "Daily": "Ежедневно",
    "Blackout window": "Окно блокировки",
    "Label": "Метка",
    "Daily (every day)": "Ежедневно (каждый день)",
    "Weekly (specific days)": "Еженедельно (определённые дни)",
    "Start day": "День начала",
    "End day": "День окончания",
    "Start time (UTC)": "Время начала (UTC)",
    "End time (UTC)": "Время окончания (UTC)",
    "Invalid time: {exc}": "Неверное время: {exc}",
    "Type": "Тип",
    "Start (UTC)": "Начало (UTC)",
    "End (UTC)": "Конец (UTC)",
    "(no label)": "(без метки)",
    "Could not load configs/schedule_config.py: {exc}": "Не удалось загрузить configs/schedule_config.py: {exc}",

    # --- timeframe tab ---
    "Adding a timeframe here doesn't create a market that uses it -- "
    "that still needs an entry in configs/market_config.py.": (
        "Добавление таймфрейма здесь не создаёт рынок, который его использует -- "
        "для этого всё ещё нужна запись в configs/market_config.py."
    ),
    "Key": "Ключ",
    "Window": "Окно",
    "Active windows (elapsed)": "Активные окна (прошедшее время)",
    "Join active?": "Подключение к активной?",
    "Used by markets": "Используется рынками",
    "Add timeframe...": "Добавить таймфрейм...",
    "Could not load configs/timeframe_config.py: {exc}": "Не удалось загрузить configs/timeframe_config.py: {exc}",
    "(none)": "(нет)",
    "Yes": "Да",
    "No": "Нет",
    "Timeframe": "Таймфрейм",
    "Key (e.g. 30m)": "Ключ (например, 30m)",
    "Window (seconds)": "Окно (секунды)",
    "Prepare before start (seconds)": "Подготовка до начала (секунды)",
    "May join a session already in progress": "Может подключаться к уже идущей сессии",
    "Active windows (elapsed MM:SS-MM:SS, comma-separated)": "Активные окна (прошедшее MM:SS-MM:SS, через запятую)",
    "Key is required.": "Ключ обязателен.",
    "Timeframe {key!r} already exists.": "Таймфрейм {key!r} уже существует.",
    "Window (seconds) must be a positive whole number.": "«Окно (секунды)» должно быть положительным целым числом.",
    "Prepare before start must be 0 or a positive whole number.": (
        "«Подготовка до начала» должна быть 0 или положительным целым числом."
    ),
    "Active window {chunk!r} must look like MM:SS-MM:SS": "Активное окно {chunk!r} должно выглядеть как MM:SS-MM:SS",
    "Active window {chunk!r}: times must be MM:SS": "Активное окно {chunk!r}: время должно быть в формате MM:SS",
    "Active window {chunk!r}: times must not be negative": "Активное окно {chunk!r}: время не может быть отрицательным",
    "Active window {chunk!r}: start must be before end": "Активное окно {chunk!r}: начало должно быть раньше конца",
    "Active window {chunk!r}: end exceeds the {window_seconds}s window": (
        "Активное окно {chunk!r}: конец превышает окно в {window_seconds}с"
    ),
    "At least one active window is required (e.g. 04:30-05:00)": (
        "Требуется хотя бы одно активное окно (например, 04:30-05:00)"
    ),
    "Cannot remove": "Невозможно удалить",
    "Timeframe {key!r} is used by market(s) {markets}. "
    "Change or remove those markets in configs/market_config.py first.": (
        "Таймфрейм {key!r} используется рынком(ами) {markets}. "
        "Сначала измените или удалите эти рынки в configs/market_config.py."
    ),
    "At least one timeframe is required.": "Требуется хотя бы один таймфрейм.",

    # --- run tab ---
    "Market": "Рынок",
    "Live trading (real orders)": "Реальная торговля (настоящие ордера)",
    "Advanced (blank = main.py default)": "Дополнительно (пусто = значение по умолчанию main.py)",
    "Evaluate every (s)": "Периодичность оценки (с)",
    "Order book poll (s)": "Опрос стакана (с)",
    "Retry (s)": "Повтор (с)",
    "Start": "Запустить",
    "Stop": "Остановить",
    "Idle.": "Ожидание.",
    "Stopping while live trading is active can hard-kill the process mid-order, "
    "with no local record of the outcome -- prefer letting the current session finish.": (
        "Остановка во время реальной торговли может принудительно завершить процесс "
        "посреди ордера без локальной записи результата -- лучше дождаться конца сессии."
    ),
    "Autoscroll": "Автопрокрутка",
    "Translate logs": "Переводить логи",
    "Could not resolve timeframe: {exc}": "Не удалось определить таймфрейм: {exc}",
    "may join a session already in progress": "может подключиться к уже идущей сессии",
    "waits for the next window boundary": "ждёт следующей границы окна",
    "Timeframe {key}: {window_seconds}s window, trades during elapsed {windows_text} ({join_text})": (
        "Таймфрейм {key}: окно {window_seconds}с, торговля в прошедшем интервале "
        "{windows_text} ({join_text})"
    ),
    "{name} must be a positive number.": "«{name}» должно быть положительным числом.",
    "Evaluate every": "Периодичность оценки",
    "Order book poll": "Опрос стакана",
    "Retry": "Повтор",
    "Missing credentials": "Отсутствуют учётные данные",
    "Can't start live trading: {exc}\n\nSet up credentials in the Credentials tab first.": (
        "Невозможно начать реальную торговлю: {exc}\n\nСначала настройте учётные данные "
        "на вкладке «Учётные данные»."
    ),
    "Confirm live trading": "Подтвердите реальную торговлю",
    "This will place real orders on Polymarket. Continue?": (
        "Это разместит реальные ордера на Polymarket. Продолжить?"
    ),
    "Running: python main.py {argv}": "Запущено: python main.py {argv}",
    "Stopping...": "Остановка...",
    "Stopped.": "Остановлено.",
    "Bot exited unexpectedly (code {code}). See log above.": (
        "Бот неожиданно завершился (код {code}). Смотрите лог выше."
    ),
    "Idle. Start runs every enabled bot in the roster.": (
        "Ожидание. Запуск включает всех активных ботов в списке."
    ),
    "Merged log (all bots)": "Общий лог (все боты)",
    "(configured bots)": "(настроенные боты)",

    # --- credentials tab ---
    "Funder address": "Адрес funder",
    "Private key": "Приватный ключ",
    "Derive & Save": "Получить и сохранить",
    "Refresh status": "Обновить статус",
    "No credentials saved yet.": "Учётные данные ещё не сохранены.",
    ".env is present but incomplete: {exc}": ".env найден, но неполон: {exc}",
    "Credentials found (funder {masked}).": "Учётные данные найдены (funder {masked}).",
    "Both funder address and private key are required.": "Требуются адрес funder и приватный ключ.",
    "Deriving API credentials via Polymarket CLOB... this can take a few seconds.": (
        "Получение API-ключей через Polymarket CLOB... это может занять несколько секунд."
    ),
    "Could not derive credentials: {payload}": "Не удалось получить учётные данные: {payload}",
    "Credentials saved to .env.": "Учётные данные сохранены в .env.",

    # --- app.py ---
    "Strategy": "Стратегия",
    "Risk": "Риск",
    "Schedule": "Расписание",
    "Timeframes": "Таймфреймы",
    "Run": "Запуск",
    "Credentials": "Учётные данные",
    "Bot is running": "Бот запущен",
    "Stop the bot on the Run tab before closing this window.": (
        "Остановите бота на вкладке «Запуск» перед закрытием этого окна."
    ),
    "Strategy (defaults)": "Стратегия (по умолчанию)",
    "Risk (global)": "Риск (общий)",
    "Schedule (default)": "Расписание (по умолчанию)",
    "Stats (all bots)": "Статистика (все боты)",
    "Settings": "Настройки",
    "Logs": "Логи",

    # --- slot status bar ---
    "No bot is currently trading yet": "Пока ни один бот не торгует",
    "Active: {bot_id}": "Активен: {bot_id}",
    "Waiting: {bot_ids}": "Ожидают: {bot_ids}",

    # --- roster ---
    "Bot": "Бот",
    "On": "Вкл",
    "Add...": "Добавить...",
    "Remove": "Удалить",
    "Up": "Вверх",
    "Down": "Вниз",
    "Double-click a bot to toggle it on/off (takes effect on next Start).": (
        "Дважды щёлкните бота, чтобы включить/выключить (вступит в силу при следующем запуске)."
    ),
    "GLOBAL": "ОБЩЕЕ",
    "(untagged legacy)": "(без метки, устаревшее)",
    "Add bot": "Добавить бота",
    "Bot id": "ID бота",
    "Add": "Добавить",
    "Bot id is required.": "Требуется ID бота.",
    "Bot id {bot_id!r} is already in use.": "ID бота {bot_id!r} уже используется.",
    "Remove bot": "Удалить бота",
    "Remove {bot_id} from the manifest? Its own ledger history and log lines "
    "are kept, just no longer tagged to a configured bot.": (
        "Удалить {bot_id} из манифеста? Его история сделок и строки лога "
        "сохранятся, просто больше не будут привязаны к настроенному боту."
    ),

    # --- bot_tabs ---
    "Bot {bot_id!r} no longer exists.": "Бот {bot_id!r} больше не существует.",
    "Strategy settings": "Настройки стратегии",
    "Bet sizing mode": "Режим расчёта ставки",
    "Fixed bet amount (USD, if mode=fixed)": (
        "Фиксированная сумма ставки (USD, если режим = фиксированная)"
    ),
    "Fixed bet amount": "Фиксированная сумма ставки",

    # --- stats tab ---
    "Stats": "Статистика",
    "Summary": "Сводка",
    "Refresh": "Обновить",
    "Clear history": "Очистить историю",
    "This permanently deletes all recorded session/trade history. Continue?": (
        "Это навсегда удалит всю записанную историю сессий/сделок. Продолжить?"
    ),
    "Time": "Время",
    "Side": "Сторона",
    "Entry price": "Цена входа",
    "Amount (USD)": "Сумма (USD)",
    "Result": "Результат",
    "Closed via": "Закрыто через",
    "Resolution": "Разрешение рынка",
    "Take profit": "Тейк-профит",
    "Stop loss": "Стоп-лосс",
    "P&L (USD)": "P&L (USD)",
    "WIN": "ПОБЕДА",
    "LOSS": "ПОРАЖЕНИЕ",
    "PENDING": "ОЖИДАНИЕ",
    "n/a": "н/д",
    "Sessions seen: {sessions}    Trades placed: {trades}\n"
    "Wins: {wins}    Losses: {losses}    Win rate: {win_rate}\n"
    "Profit factor: {profit_factor}    Total P&L: ${total_pnl}": (
        "Сессий увидено: {sessions}    Сделок открыто: {trades}\n"
        "Побед: {wins}    Поражений: {losses}    Процент побед: {win_rate}\n"
        "Profit factor: {profit_factor}    Итого P&L: ${total_pnl}"
    ),
}

WEEKDAY_RU: dict[str, str] = {
    "Monday": "Понедельник",
    "Tuesday": "Вторник",
    "Wednesday": "Среда",
    "Thursday": "Четверг",
    "Friday": "Пятница",
    "Saturday": "Суббота",
    "Sunday": "Воскресенье",
}
WEEKDAY_EN: dict[str, str] = {ru: en for en, ru in WEEKDAY_RU.items()}

# BetSizingMode's own .value strings (see strategies/types.py) are plain
# snake_case, not meant to be shown to a user directly -- same shape as
# WEEKDAY_RU/WEEKDAY_EN above: the combobox displays this dict's Russian
# values, and the reverse dict maps a selection back to the .value string
# CandleStreakSettings actually expects.
BET_SIZING_MODE_RU: dict[str, str] = {
    "percent_of_bank": "Процент от банка",
    "fixed": "Фиксированная сумма",
}
BET_SIZING_MODE_EN: dict[str, str] = {ru: en for en, ru in BET_SIZING_MODE_RU.items()}


def t(text: str, **kwargs: object) -> str:
    template = RU.get(text, text)
    return template.format(**kwargs) if kwargs else template
