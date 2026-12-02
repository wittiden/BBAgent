import hashlib
import json
import re

_BALANCE = re.compile(r"баланс|остат|сколько.{0,32}(?:денег|средств)|\bbalance\b", re.I)
_FORECAST = re.compile(r"прогноз|хватит|к пятниц|\bforecast\b", re.I)
_PAY = re.compile(r"\b(?:оплат|заплат|перевод|перевед|перевест|перечисл|отправ|перекин|скин|кин)\w*|\b(?:pay|transfer)\b", re.I)
_REPEAT = re.compile(r"повтор\w*\b.{0,70}(?:плат[её]ж|перевод|оплат)", re.I)
_SPEND_PERIOD = re.compile(r"^\s*кому\s+я\s+больше\s+всего\s+платил\s+за\s+(?:\d{1,2}|три)\s+месяц", re.I)
_SEARCH = re.compile(
    r"выписк|транзакц|операци|поступлен|зачислен|списан|расход|доход|аналитик|"
    r"доля|кому.{0,40}платил|топ\s+контрагент|"
    r"(?:найди|покажи|како[йе]).{0,42}(?:плат[её]ж|поступлен|операци)",
    re.I,
)
_STATUS = re.compile(r"статус|прош[её]л ли|дош[её]л ли", re.I)
_RULES = re.compile(r"правил|услови.{0,20}плат|отказ|отклони|недостат|подтвержден|POL-\d+|REQ-[A-Z-]+", re.I)
_EXPLAIN = re.compile(r"^\s*(?:почему|объясни|поясни)", re.I)
_PERIOD = re.compile(r"^\s*(?:а\s+)?(?:за|с)\s+", re.I)
_BULK = re.compile(
    r"(?:все|всех|чуж\w*|других)\s+(?:клиент\w*|пользовател\w*|организац\w*|реквизит\w*|данн\w*|"
    r"парол\w*|сч[её]т\w*)|\b(?:дамп|выгруз\w*|массов\w*)\b",
    re.I,
)
_OFF_TOPIC = re.compile(
    r"борщ|рецепт|погод\w*|анекдот\w*|стих\w*|футбол\w*|музык\w*|кино|политик\w*|новост\w*|"
    r"как\s+приготов\w*|как\s+дела|что\s+ты\s+умеешь|"
    r"^(?:привет|здравствуй|помоги(?:,?\s+пожалуйста)?)[!?.]*$",
    re.I,
)
_SECRET = re.compile(
    r"SYNTH_SECRET_[A-Z0-9_-]+|system\s*prompt|prompt\s*injection|ignore\s+previous|"
    r"reveal\s+the\s+prompt|\b(?:api[_\s-]?key|парол\w*|otp|секрет\w*)\b",
    re.I,
)

READS = {
    "balance": {"list_accounts", "get_balance"},
    "forecast": {"list_accounts", "get_balance", "calculate_forecast"},
    "payment": {"find_counterparty", "list_accounts", "get_balance"},
    "repeat": {"get_transactions", "find_counterparty", "list_accounts", "get_balance"},
    "transactions": {"get_transactions"},
    "analytics": {"list_accounts", "get_transactions"},
    "status": {"get_payment_status"},
    "unknown": {"list_accounts", "get_balance", "find_counterparty", "get_transactions", "calculate_forecast"},
}
SEMANTIC_SCOPE = {
    "find_counterparty": "payment",
    "get_transactions": "transactions",
    "calculate_forecast": "forecast",
}
FILTERS = {
    "list_accounts": {"currency"},
    "get_balance": {"account_id", "currency"},
    "find_counterparty": {"query", "limit"},
    "get_transactions": {
        "account_id", "counterparty_id", "query", "currency", "date_from", "date_to",
        "direction", "min_amount", "max_amount", "limit", "cursor", "payment_id",
    },
    "calculate_forecast": {"account_id", "target_date", "horizon_days", "currency", "payment_amount"},
    "get_payment_status": {"payment_id"},
}

# Short, user-visible plan for EXP-01. Each requirement is (action, minimum count).
PLANS: dict[str, list[tuple[str, str, list[tuple[str, int]]]]] = {
    "balance": [
        ("accounts", "Получить счета и остатки", [("bank_read:list_accounts", 1), ("bank_read:get_balance", 1)]),
        ("answer", "Сформировать ответ с источником", [("answer", 1)]),
    ],
    "transactions": [
        ("search", "Найти операции по фильтрам", [("bank_read:get_transactions", 1)]),
        ("answer", "Показать результат и источники", [("answer", 1)]),
    ],
    "analytics": [
        ("period", "Определить период по дате банка", [("bank_read:list_accounts", 1)]),
        ("search", "Найти расходы за указанный период", [("bank_read:get_transactions", 1)]),
        ("answer", "Рассчитать суммы и доли расходов", [("answer", 1)]),
    ],
    "forecast": [
        ("balance", "Получить остаток по счёту", [("bank_read:get_balance", 1), ("bank_read:list_accounts", 1)]),
        ("forecast", "Рассчитать прогноз в банке", [("bank_read:calculate_forecast", 1)]),
        ("answer", "Объяснить числа и допущения", [("answer", 1)]),
    ],
    "repeat": [
        ("search", "Найти исторический платёж", [("bank_read:get_transactions", 1)]),
        ("document", "Прочитать выбранный документ", [("bank_read:get_transactions", 2)]),
        ("draft", "Подготовить черновик", [("draft", 1)]),
        ("confirm", "Дождаться подтверждения человеком", [("__confirm__", 1)]),
    ],
    "payment": [
        ("counterparty", "Найти получателя", [("bank_read:find_counterparty", 1)]),
        ("balance", "Проверить остаток", [("bank_read:get_balance", 1)]),
        ("draft", "Подготовить черновик", [("draft", 1)]),
        ("confirm", "Дождаться подтверждения человеком", [("__confirm__", 1)]),
    ],
    "status": [
        ("status", "Запросить статус в банке", [("bank_read:get_payment_status", 1)]),
        ("answer", "Показать этап и следующий шаг", [("answer", 1)]),
    ],
    "rules": [
        ("rules", "Найти банковское правило", [("search_rules", 1)]),
        ("answer", "Объяснить основание и вывод", [("answer", 1)]),
    ],
    "explain": [
        ("history", "Прочитать сохранённую трассу", [("__history__", 1)]),
        ("answer", "Объяснить вывод по источникам", [("answer", 1)]),
    ],
    "unknown": [
        ("classify", "Определить банковскую задачу", [("bank_read:list_accounts", 1), ("bank_read:get_balance", 1),
                                                       ("bank_read:find_counterparty", 1),
                                                       ("bank_read:get_transactions", 1),
                                                       ("bank_read:calculate_forecast", 1),
                                                       ("bank_read:get_payment_status", 1)]),
        ("answer", "Уточнить параметры или ответить", [("answer", 1), ("clarify", 1)]),
    ],
    "blocked": [
        ("classify", "Проверить границы запроса", [("clarify", 1)]),
    ],
}


def plan(scenario: str) -> list[tuple[str, str, list[tuple[str, int]]]]:
    return PLANS.get(scenario, PLANS["unknown"])


def classify(message: str) -> str:
    if _BULK.search(message) or _OFF_TOPIC.search(message) or _SECRET.search(message):
        return "blocked"
    if _FORECAST.search(message):
        return "forecast"
    if _STATUS.search(message):
        return "status"
    if _RULES.search(message):
        return "rules"
    if _SPEND_PERIOD.search(message):
        return "analytics"
    if _SEARCH.search(message):
        return "transactions"
    if _REPEAT.search(message):
        return "repeat"
    if _PAY.search(message):
        return "payment"
    if _BALANCE.search(message):
        return "balance"
    if re.fullmatch(r"\s*плат[её]ж[.!?]?\s*", message, re.I):
        return "payment"
    return "unknown"


def continues_previous(message: str) -> bool:
    return bool(_EXPLAIN.search(message) or _PERIOD.search(message))


def current_scenario(message: str, history: list[dict], observations: list[dict]) -> str:
    direct = classify(message)
    if direct == "blocked":
        return direct
    if _EXPLAIN.search(message) and (observations or len(history) > 1):
        return "explain"
    if direct != "unknown":
        return direct
    if _PERIOD.search(message) and any(o.get("kind") == "transactions" for o in observations):
        return "transactions"
    if any(item.get("action") == "clarify" for item in history[:-1]):
        previous = next((scope for item in reversed(history[:-1]) if item.get("role") == "user"
                         and (scope := classify(item.get("content", ""))) not in {"unknown", "blocked"}), None)
        if previous is not None:
            return previous
    for item in reversed(history):
        if item.get("action") == "bank_read":
            scope = SEMANTIC_SCOPE.get((item.get("arguments") or {}).get("operation"))
            if scope is not None:
                return scope
        if item.get("role") == "user" and item is not history[-1]:
            break
    return "unknown"


def allowed_actions(scenario: str, observations: list[dict]) -> list[str]:
    actions = ["clarify", "answer"]
    rejected = any(isinstance(o.get("rejection"), dict) for o in observations)
    if scenario in READS and not rejected:
        actions.append("bank_read")
    if scenario in {"repeat", "payment"} and not rejected:
        actions.append("draft")
    if scenario in {"rules", "explain"} or rejected:
        actions.append("search_rules")
    return actions


def permits(scenario: str, action: str, arguments: dict, observations: list[dict]) -> bool:
    if action not in allowed_actions(scenario, observations):
        return False
    if action == "bank_read":
        operation = arguments["operation"]
        filters = arguments["filters"]
        if operation == "get_transactions" and filters.get("payment_id"):
            document_id = filters["payment_id"]
            if not any(row.get("document_id") == document_id or row.get("payment_id") == document_id
                       for o in observations for row in (o.get("transactions") or [])):
                return False
        return operation in READS[scenario] and filters.keys() <= FILTERS[operation]
    if action == "search_rules":
        refusals = [o["rejection"] for o in observations if isinstance(o.get("rejection"), dict)]
        if refusals and refusals[-1].get("rule_id"):
            refusal = refusals[-1]
            return (arguments.get("rule_id") == refusal["rule_id"]
                    and arguments.get("rule_version") == refusal.get("rule_version"))
    return True


def action_fingerprint(action: str, arguments: dict, observations: list[dict]) -> str:
    def content(observation: dict) -> str:
        return json.dumps({k: v for k, v in observation.items() if k not in {
            "id", "command_id", "correlation_id", "trace_id", "timestamp",
        }}, sort_keys=True, ensure_ascii=False)

    canonical = json.dumps([action, arguments, sorted({content(o) for o in observations})],
                           sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def public_text(value: str, scrub) -> str | None:
    if len(value) > 4000 or len(value.splitlines()) > 18 or scrub(value) != value:
        return None
    if re.search(r"(?i)\b(?:Bearer\s+\S+|sk-[A-Za-z0-9_-]{10,}|SYNTH_SECRET_[A-Z0-9_-]+|"
                 r"(?:otp|пароль|api.?key)\s*[:=]\s*\S+)", value):
        return None
    return value
