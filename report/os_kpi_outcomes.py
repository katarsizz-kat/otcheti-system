"""Separate facts about the guest outcome from journal-entry exceptions."""
from collections import Counter
import re

from report.os_kpi_pilot import (
    ENTRY, REVIEW, SOLVED, SOURCE_REVIEW, UNSOLVED, ISSUED, NEG, compensation,
    is_delay_template, norm,
)
from report.os_kpi_bitrix import explicit_outcome
from report.os_kpi_reviews import MANUAL_COLUMN
from report.os_work.constants import OS_CRM_ACCOUNTS

WORK = "В работе"
NEEDS = "Нужно решить"
GAP = "Не хватает данных"
CHECK = "Нужно сверить исход"
GUEST_STATES = (NEEDS, WORK, CHECK, GAP, SOLVED)
COLS = ("Тикет", "Дата", "Город", "Ресторан №", "Телефон гостя", "Канал", "Сотрудник",
        "Категория", "Суть", "Строка журнала ОС", "Ручной разбор")
DONE = re.compile(r"\b(?:вернули (?:вам )?(?:деньги|оплату)|привезли (?:вам )?(?:взамен|недостающ\w*)|"
                  r"(?:вам )?заменили заказ)\b")


def message_result(messages, evidence=None):
    if evidence and evidence.reply:
        actual = explicit_outcome(evidence.reply.text, norm, completed_only=True)
        if actual == "компенсация гостю подтверждена":
            return SOLVED, "В Битриксе подтверждена выдача компенсации"
        if actual == "действие для гостя подтверждено":
            return SOLVED, "В Битриксе подтверждено выполненное решение"
    for m in messages:
        if m.pre_history or m.kind != "staff" or m.author not in OS_CRM_ACCOUNTS:
            continue
        t = norm(m.text)
        if not is_delay_template(t) and not NEG.search(t) and not re.search(
                r"\b(?:не|если|когда|чтобы|как будто)\b", t):
            if ISSUED.search(t):
                return SOLVED, "Оператор подтвердил выдачу компенсации в чате"
            if DONE.search(t):
                return SOLVED, "Оператор подтвердил выполненное решение в чате"
    if compensation(messages) is True:
        return WORK, "Компенсацию предложили, выполнение не подтверждено"
    if evidence and evidence.transfer:
        return WORK, "Передача в ресторан подтверждена, итог пока не подтверждён"
    return None


def guest_outcome(row):
    state, why = row["Итог"], row["Почему"]
    if row["Канал"] == "Форма обратной связи":
        if state in {SOLVED, UNSOLVED}:
            return (SOLVED if state == SOLVED else NEEDS), why
    elif row.get("_guest_result"):
        return tuple(row["_guest_result"])
    if state == SOURCE_REVIEW:
        return GAP, why
    if state == UNSOLVED:
        return NEEDS, "По доступной истории решение не найдено"
    if state in (SOLVED, ENTRY):
        return CHECK, "Есть признак компенсации, выполнение нужно подтвердить"
    return CHECK, why


def guest_rows(cases):
    result = []
    for r in cases:
        if r["Жалоба в отчёте"] != "Да" or r.get(MANUAL_COLUMN) == "Не жалоба":
            continue
        status, why = guest_outcome(r)
        result.append({"Итог": status, "Почему": why, **{c: r.get(c) for c in COLS}})
    return sorted(result, key=lambda x: (GUEST_STATES.index(x["Итог"]), str(x["Дата"]), str(x["Тикет"])))


def entry_extras(cases):
    result = []
    for r in cases:
        manual = r.get(MANUAL_COLUMN)
        if r["Жалоба в отчёте"] != "Да" or manual in {"Не жалоба", "Обработано корректно"}:
            continue
        if manual in {"Не внесена жалоба", "Компенсация не внесена"}:
            status, reason = "Ошибка", manual + " (ручная проверка)"
        elif r["Итог"] == ENTRY:
            has_row = r.get("Строка журнала ОС") is not None
            status = "Ошибка" if has_row else "Нужно сверить"
            reason = "Компенсация не внесена" if has_row else "Не найдена запись о жалобе с компенсацией"
        else:
            continue
        result.append({"Проверка": status, "Почему": reason, **{c: r.get(c) for c in COLS}})
    return result


def update_guest_counts(rows, totals, operators):
    solved = [r for r in rows if r["Итог"] == SOLVED]
    totals["solved"] = len(solved)
    by_operator = Counter(r["Сотрудник"] for r in solved)
    for r in operators:
        r["Решены"] = by_operator[r["Сотрудник"]]
