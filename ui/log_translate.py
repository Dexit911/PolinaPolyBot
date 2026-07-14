"""Best-effort Russian translation of the bot subprocess's log output.

This is a pure text transformation applied to lines already printed by the
subprocess (see ui/bot_process.py) -- it never touches bot/logging_setup.py
or any of the log_trade_event()/logger.*() call sites that generate the
original English text. It works by pattern-matching the small, known set
of message shapes those call sites produce (enumerated by reading every
log_trade_event/logger.info/logger.exception call in bot/, trading/, and
market/listeners.py) and substituting the static wording while preserving
embedded dynamic values (prices, timestamps, slugs) untouched.

Coverage is deliberately bounded, not exhaustive: anything that doesn't
match a known shape -- most notably Python tracebacks from an uncaught
exception -- passes through in English rather than being guessed at. If
the bot's log wording changes later, this simply stops matching those
lines (they fall back to English) rather than producing something wrong.
"""

from __future__ import annotations

import re

# The optional \[\S+\] token is the [bot_id] tag bot/logging_setup.py's
# format inserts between the level and the logger name -- kept inside the
# preserved prefix so translation never has to see or re-attach it.
_PREFIX = re.compile(
    r"^(?P<prefix>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}\s+\S+\s+(?:\[\S+\]\s+)?\S+:\s)(?P<message>.*)$"
)

# Whole-message templates: the ENTIRE message after the logging prefix must
# match for these to apply. Most log_trade_event/RuleResult.reason messages
# are exactly one of these with nothing else appended.
_WHOLE_MESSAGE_RULES: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"^Started market session (?P<slug>\S+) \((?P<start>-?\d+) -> (?P<end>-?\d+)\) timeframe=(?P<tf>\S+)$"),
        r"Начата торговая сессия \g<slug> (\g<start> -> \g<end>) таймфрейм=\g<tf>",
    ),
    (
        re.compile(r"^Waiting for next (?P<key>\S+) window boundary at (?P<ts>-?\d+); preparing in (?P<n>\d+)s$"),
        r"Ожидание следующей границы окна \g<key> в \g<ts>; подготовка через \g<n>с",
    ),
    (
        re.compile(r"^Anchor price captured: (?P<price>[\d.]+) at (?P<ts>-?\d+)$"),
        r"Опорная цена зафиксирована: \g<price> в \g<ts>",
    ),
    (
        re.compile(r"^Waiting for live data: (?P<labels>.+)$"),
        r"Ожидание рыночных данных: \g<labels>",
    ),
    (re.compile(r"^Max trades per session must be greater than 0$"), "Максимум сделок за сессию должен быть больше 0"),
    (re.compile(r"^Market session is finished$"), "Торговая сессия завершена"),
    (re.compile(r"^Max trades per session reached$"), "Достигнут максимум сделок за сессию"),
    (re.compile(r"^Outside active timeframe window$"), "Вне активного окна таймфрейма"),
    (re.compile(r"^Risk rules disabled$"), "Правила риска отключены"),
    (re.compile(r"^Risk rules allow trading$"), "Правила риска разрешают торговлю"),
    (re.compile(r"^Session rules allow heartbeat$"), "Правила сессии разрешают проверку"),
    (
        re.compile(r"^Waiting for trading schedule(?P<label> \([^)]*\))? to allow trading again; resumes (?P<resumes>.+)$"),
        r"Ожидание разрешения по расписанию\g<label> для возобновления торговли; возобновление \g<resumes>",
    ),
    (
        re.compile(r"^Wallet balance \$(?P<bal>[\d.]+) reached the stop floor \$(?P<floor>[\d.]+)$"),
        r"Баланс кошелька $\g<bal> достиг нижнего предела $\g<floor>",
    ),
    (
        re.compile(r"^Wallet balance \$(?P<bal>[\d.]+) reached the profit target \$(?P<target>[\d.]+)$"),
        r"Баланс кошелька $\g<bal> достиг целевой прибыли $\g<target>",
    ),
    (
        re.compile(r"^(?P<n>\d+) consecutive losses reached the limit (?P<limit>\d+)$"),
        r"\g<n> убытков подряд достигли предела \g<limit>",
    ),
    (
        re.compile(r"^Session resolved (?P<outcome>UP|DOWN) \(held (?P<held>UP|DOWN)\); consecutive_losses=(?P<n>\d+)$"),
        r"Сессия завершилась \g<outcome> (удерживали \g<held>); убытков подряд=\g<n>",
    ),
    (re.compile(r"^Paper trade accepted: (?P<order>.+)$"), r"Бумажная сделка принята: \g<order>"),
    (re.compile(r"^Live order accepted: (?P<resp>.+)$"), r"Реальный ордер принят: \g<resp>"),
    (re.compile(r"^Live order rejected: (?P<resp>.+)$"), r"Реальный ордер отклонён: \g<resp>"),
    (re.compile(r"^Order has no amount_usd$"), "У ордера нет amount_usd"),
    (
        re.compile(r"^Order amount \$(?P<amt>[\d.]+) exceeds max_live_trade_usd \$(?P<max>[\d.]+)$"),
        r"Сумма ордера $\g<amt> превышает max_live_trade_usd $\g<max>",
    ),
    (re.compile(r"^Balance check failed: (?P<exc>.+)$"), r"Проверка баланса не удалась: \g<exc>"),
    (
        re.compile(r"^Insufficient balance: \$(?P<avail>[\d.]+) < \$(?P<need>[\d.]+)$"),
        r"Недостаточно средств: $\g<avail> < $\g<need>",
    ),
    (re.compile(r"^Order failed: (?P<exc>.+)$"), r"Ордер не выполнен: \g<exc>"),
    (re.compile(r"^Market session failed; retrying soon$"), "Сессия завершилась ошибкой; повтор скоро"),
    (
        re.compile(r"^Chainlink listener disconnected; retrying in (?P<n>[\d.]+)s$"),
        r"Слушатель Chainlink отключился; повтор через \g<n>с",
    ),
    (re.compile(r"^Order-book updater failed; retrying next poll$"), "Не удалось обновить стакан; повтор при следующем опросе"),
    (
        re.compile(r"^Skipping trade: (?P<outcome>UP|DOWN) ask dropped from (?P<from>[\d.]+) to (?P<to>[\d.]+), past buy_slippage (?P<allow>[\d.]+)$"),
        r"Сделка пропущена: цена \g<outcome> изменилась с \g<from> до \g<to>, превышен допуск buy_slippage \g<allow>",
    ),
    (
        re.compile(r"^Skipping trade: price difference moved from (?P<from>-?[\d.]+) to (?P<to>-?[\d.]+), past price_difference_slippage (?P<allow>[\d.]+)$"),
        r"Сделка пропущена: разница цен изменилась с \g<from> до \g<to>, превышен допуск price_difference_slippage \g<allow>",
    ),
    (
        re.compile(r"^Skipping trade: trading slot unavailable \((?P<reason>.+)\)$"),
        r"Сделка пропущена: торговый слот занят (\g<reason>)",
    ),
    (re.compile(r"^Trading slot claimed$"), "Торговый слот занят этим ботом"),
    (re.compile(r"^Trading slot released$"), "Торговый слот освобождён"),
    # trading/pending_resolution.py -- the slow, Gamma-confirmed Stats ledger
    # path, distinct from the outcome catalog lines below.
    (
        re.compile(r"^Stats ledger: (?P<slug>\S+) still awaiting Gamma confirmation \(not the outcome catalog, which already resolved this via RTDS\)$"),
        r"Статистика: \g<slug> всё ещё ожидает подтверждения Gamma (это не каталог исходов, который уже определил результат через RTDS)",
    ),
    (
        re.compile(r"^Stats ledger: (?P<slug>\S+) confirmed (?P<outcome>UP|DOWN) by Gamma$"),
        r"Статистика: \g<slug> подтверждён Gamma как \g<outcome>",
    ),
    # trading/outcome_catalog/ -- the fast, self-computed catalog (bot/
    # session.py, bot/loop.py, trading/outcome_catalog/backfill.py). The
    # trailing UP[rtds]/DOWN[gamma]/ISO-timestamp lists are left as-is,
    # same "preserve embedded dynamic values" rule as everywhere else.
    (
        re.compile(r"^Catalog: outcome computed: (?P<outcome>UP|DOWN) for window ending (?P<iso>.+)$"),
        r"Каталог: исход вычислен: \g<outcome> для окна, заканчивающегося \g<iso>",
    ),
    (
        re.compile(r"^Catalog going into (?P<slug>\S+): (?P<list>.+)$"),
        r"Каталог перед началом \g<slug>: \g<list>",
    ),
    (
        re.compile(r"^Catalog: startup backfill, (?P<slug>\S+) not resolved by Gamma yet, still waiting$"),
        r"Каталог: начальная загрузка, \g<slug> ещё не подтверждён Gamma, ожидание",
    ),
    (
        re.compile(r"^Catalog: startup Gamma backfill complete for (?P<key>\S+): (?P<list>.+)$"),
        r"Каталог: начальная загрузка Gamma завершена для \g<key>: \g<list>",
    ),
]

# Substring fragments: applied in sequence (re.sub) when no whole-message
# rule matched -- covers the heartbeat line, which concatenates a strategy
# reason with an optional price-snapshot suffix rather than being one fixed
# template itself.
_SUBSTRING_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"Current price equals the price to beat"), "Текущая цена равна цене для сравнения"),
    (
        re.compile(r"Positive difference (?P<diff>-?[\d.]+) has not reached UP threshold (?P<th>-?[\d.]+)"),
        r"Положительная разница \g<diff> не достигла порога UP \g<th>",
    ),
    (
        re.compile(r"Negative difference (?P<diff>-?[\d.]+) has not reached DOWN threshold -(?P<th>-?[\d.]+)"),
        r"Отрицательная разница \g<diff> не достигла порога DOWN -\g<th>",
    ),
    (re.compile(r"(?P<outcome>UP|DOWN) ask price is not available"), r"Цена продажи \g<outcome> недоступна"),
    (
        re.compile(
            r"(?P<outcome>UP|DOWN) ask price (?P<price>-?[\d.]+) is outside the allowed range "
            r"\[(?P<lo>-?[\d.]+), (?P<hi>-?[\d.]+)\]"
        ),
        r"Цена продажи \g<outcome> \g<price> вне допустимого диапазона [\g<lo>, \g<hi>]",
    ),
    (
        re.compile(r"(?P<outcome>UP|DOWN) entry conditions were met: difference=(?P<diff>-?[\d.]+), ask=(?P<price>-?[\d.]+)"),
        r"Условия входа \g<outcome> выполнены: разница=\g<diff>, цена=\g<price>",
    ),
    (
        re.compile(r"Current price difference: \$(?P<diff>-?[\d.]+) Price to beat: \$(?P<ptb>-?[\d.]+)"),
        r"Текущая разница цен: $\g<diff> Цена для сравнения: $\g<ptb>",
    ),
    (re.compile(r"\bwaiting_for_data\b"), "ожидание_данных"),
    (re.compile(r"\bno_trade\b"), "нет_сделки"),
    (re.compile(r"\btrade_signal\b"), "сигнал_сделки"),
    # strategies/candle_streak.py -- substring, not whole-message, since
    # _pending_age_warning() prepends a WARNING sentence in front of one
    # of these on a late-confirmed bet, making the full line a composite
    # rather than one of these verbatim.
    (
        re.compile(
            r"WARNING: pending bet placed (?P<sec>\d+)s ago \(normally ~(?P<norm>\d+)s\) -- "
            r"check whether the market/exchange is having issues\."
        ),
        r"ПРЕДУПРЕЖДЕНИЕ: ставка ожидает подтверждения \g<sec>с (обычно ~\g<norm>с) -- "
        r"проверьте, нет ли проблем на рынке/бирже.",
    ),
    (
        re.compile(r"(?P<n>\d+)-streak of (?P<outcome>UP|DOWN) detected, betting (?P<dir>UP|DOWN) \$(?P<amt>[\d.]+)"),
        r"Обнаружена серия из \g<n> (\g<outcome>), ставка \g<dir> $\g<amt>",
    ),
    (
        re.compile(r"Loss #(?P<n>\d+), doubling to (?P<dir>UP|DOWN) \$(?P<amt>[\d.]+)"),
        r"Убыток №\g<n>, удвоение до \g<dir> $\g<amt>",
    ),
    (
        re.compile(r"Streak bet won: banked \$(?P<profit>-?[\d.]+), cumulative profit \$(?P<cum>-?[\d.]+)"),
        r"Ставка на серию выиграна: зачислено $\g<profit>, накопленная прибыль $\g<cum>",
    ),
    (
        re.compile(r"Recovery cap \((?P<n>\d+) doublings\) reached -- giving up"),
        r"Достигнут предел восстановления (\g<n> удвоений) -- отказ от продолжения",
    ),
    (
        re.compile(r"Previous window's outcome is unknown \(gap\) -- giving up"),
        "Результат предыдущего окна неизвестен (пропуск) -- отказ от продолжения",
    ),
    (
        re.compile(r"Waiting for history to confirm the previous bet's result"),
        "Ожидание истории для подтверждения результата предыдущей ставки",
    ),
    (re.compile(r"Not enough history for a streak yet"), "Пока недостаточно истории для серии"),
    (re.compile(r"No streak detected"), "Серия не обнаружена"),
    (re.compile(r"Already acted this session"), "В этой сессии уже было действие"),
]


def translate_log_line(line: str) -> str:
    """Best-effort Russian translation of one already-printed log line.

    Lines that don't start with the standard logging prefix (e.g. a
    traceback's continuation lines) or don't match any known message shape
    are returned unchanged.
    """
    match = _PREFIX.match(line)
    if match is None:
        return line

    prefix = match.group("prefix")
    message = match.group("message")

    for pattern, replacement in _WHOLE_MESSAGE_RULES:
        whole_match = pattern.match(message)
        if whole_match is not None:
            return prefix + whole_match.expand(replacement)

    translated = message
    for pattern, replacement in _SUBSTRING_RULES:
        translated = pattern.sub(replacement, translated)

    return prefix + translated
