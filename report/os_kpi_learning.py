"""Locally confirmed exceptions for whole, unambiguous informational inquiries."""
from contextlib import closing
from pathlib import Path
import re
from collections import Counter
import sqlite3

TEMPLATES = {
    "birthday-code-v1": (
        "Запрос промокода на день рождения",
        r"(?:(?:пришлите|отправьте|дайте|можно (?:мне )?(?:получить|попросить)|"
        r"как (?:мне )?получить|хочу получить) (?:мне )?(?:промо ?код|купон) "
        r"(?:на|ко) дню рождения|"
        r"(?:пришлите|отправьте|дайте|можно (?:мне )?(?:получить|попросить)|"
        r"как (?:мне )?получить|хочу получить) (?:мне )?(?:промо ?код|купон) на день рождения|"
        r"есть ли (?:промо ?код|купон|скидка) на день рождения)",
    ),
    "birthday-date-v1": (
        "Вопрос о дате рождения в профиле",
        r"(?:как|где) (?:можно )?(?:изменить|указать|поменять|добавить|посмотреть) "
        r"(?:мою |свою )?дату рождения(?: в (?:приложении|профиле|личном кабинете))?",
    ),
    "courier-location-v1": (
        "Вопрос о статусе курьера или заказа",
        r"(?:где (?:сейчас )?(?:мой |наш )?(?:курьер|заказ)|"
        r"на каком этапе (?:мой |наш )?заказ|когда (?:приедет курьер|привезут (?:мой |наш )?заказ))",
    ),
    "menu-ingredients-v1": (
        "Вопрос об ингредиентах пиццы",
        r"(?:какие ингредиенты (?:в|у) пицц[ые]|какой состав пиццы)"
        r"(?: (?:пепперони|маргарита|четыре сыра|сырный цыпленок|карбонара|мясная))?",
    ),
    "promotion-terms-v1": (
        "Вопрос об условиях акции",
        r"(?:какие условия (?:у )?(?:акции|скидки)|"
        r"где (?:можно )?посмотреть условия акции|до какого числа действует акция)",
    ),
    "payment-options-v1": (
        "Вопрос о способах оплаты",
        r"(?:какие (?:есть )?способы оплаты|"
        r"можно ли оплатить (?:заказ )?(?:наличными|картой|картой курьеру|при получении))",
    ),
}

# Strip only greetings, courtesy words, and a standalone closing. Never
# drop a second substantive message or match a fragment of a complaint.
COURTESY = re.compile(r"\b(?:здравствуйте|добрый день|доброе утро|добрый вечер|пожалуйста)\b")
CLOSING = re.compile(r"(?:[.!?]+|\n)\s*(?:большое )?спасибо(?: большое)?[.!?\s]*\Z")


def inquiry_template(body):
    body = body.lower().replace("ё", "е")
    body = CLOSING.sub("", body)
    body = COURTESY.sub(" ", body)
    body = re.sub(r"[!?,.]+", " ", body)
    body = " ".join(body.split())
    body = re.sub(r"\A(?:подскажите|скажите)\s+", "", body)
    if not body or len(body) > 160:
        return None
    return next((key for key, (_, pattern) in TEMPLATES.items() if re.fullmatch(pattern, body)), None)


def eligible_template(row):
    from report.os_kpi_pilot import REVIEW, UNSOLVED

    key = row.get("_learning_template")
    if (key in TEMPLATES and row["Итог"] in {REVIEW, UNSOLVED} and row.get("_complete")
            and row.get("Тикет") and not row.get("_case_key") and not row.get("_learning_blocked")
            and row.get("Строка журнала ОС") is None and not row.get("_transferred")
            and not row.get("Записи CSV Битрикса") and not row.get("_guest_result")
            and not row.get("Компенсация подтверждена")):
        return key
    return None


def init_learning(db):
    db.execute("""CREATE TABLE IF NOT EXISTS exclusion_examples (
        template TEXT NOT NULL, city TEXT NOT NULL, ticket INTEGER NOT NULL,
        period_start TEXT NOT NULL, period_end TEXT NOT NULL,
        PRIMARY KEY (city, ticket))""")
    db.execute("""CREATE TABLE IF NOT EXISTS exclusion_rules (
        template TEXT PRIMARY KEY, active INTEGER NOT NULL CHECK(active IN (0,1)))""")


def record_examples(db, updates, period):
    # A new report for the same ticket is not a new vote. A correction or
    # undo withdraws the corresponding example.
    for row, outcome in updates:
        if not row.get("Тикет") or row.get("_case_key"):
            continue
        key = eligible_template(row)
        city, ticket = row["Город"], row["Тикет"]
        if outcome != "Не жалоба" or not key:
            db.execute("DELETE FROM exclusion_examples WHERE city=? AND ticket=?", (city, ticket))
        elif period:
            db.execute("DELETE FROM exclusion_examples WHERE city=? AND ticket=? AND template<>?",
                       (city, ticket, key))
            db.execute("INSERT OR IGNORE INTO exclusion_examples VALUES (?, ?, ?, ?, ?)",
                       (key, city, ticket, str(period[0]), str(period[1])))


def _states(db):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"exclusion_examples", "exclusion_rules"} <= tables:
        return {}
    votes, periods = {}, {}
    for key, city, ticket, start, end in db.execute(
            "SELECT template, city, ticket, period_start, period_end FROM exclusion_examples "
            "ORDER BY period_start, period_end, city, ticket"):
        votes.setdefault(key, []).append((city, ticket, start, end))
        periods.setdefault(key, set()).add((start, end))
    flags = dict(db.execute("SELECT template, active FROM exclusion_rules"))
    return {key: {"examples": votes.get(key, []), "periods": len(periods.get(key, ())),
                  "approved": bool(flags.get(key)), "active": bool(flags.get(key)) and len(periods.get(key, ())) >= 3}
            for key in TEMPLATES if key in votes or key in flags}


def read_learning(path=None):
    from report.os_kpi_reviews import review_path

    target = review_path() if path is None else Path(path)
    if not target.is_file():
        return {}
    with closing(sqlite3.connect(target)) as db:
        return _states(db)


def set_rule(key, active, path=None):
    from contextlib import closing
    from report.os_kpi_reviews import review_path

    if key not in TEMPLATES:
        return False
    target = review_path() if path is None else Path(path)
    if not target.is_file():
        return False
    with closing(sqlite3.connect(target)) as db, db:
        state = _states(db).get(key, {})
        if active and state.get("periods", 0) < 3:
            return False
        # The enabling flag is independent of the votes and is never set by a vote.
        init_learning(db)
        db.execute("""INSERT INTO exclusion_rules VALUES (?, ?)
                      ON CONFLICT(template) DO UPDATE SET active=excluded.active""", (key, int(active)))
    return True


def apply_exclusions(rows, states):
    """Suppress only provisional cases with no conflicting evidence."""
    hidden, annotated = {}, []
    occurrences = Counter((row["Город"], row.get("Тикет")) for row in rows)
    for row in rows:
        key = eligible_template(row)
        if (key and states.get(key, {}).get("active") and not row.get("Ручной разбор")
                and occurrences[row["Город"], row.get("Тикет")] == 1):
            hidden[row["Город"], row["Тикет"]] = TEMPLATES[key][0]
            row = {**row, "Ручной разбор": "Не жалоба", "_auto_excluded": True}
        annotated.append(row)
    return annotated, hidden
