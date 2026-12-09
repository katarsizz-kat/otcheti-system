"""Supplementary sections for the unified local OS report, using the pilot's timing rules."""
from collections import Counter, defaultdict
from datetime import date, timedelta
import hashlib
import io
import re

import pandas as pd

from report.os_control_complaints import constants as cc
from report.os_control_complaints.builder import build_complaints_control_report
from report.os_control_complaints.phone import normalize_phone
from report.os_work.constants import OS_BITRIX_AUTHORS
from report.os_control_complaints.models import ControlReportRequest, ControlSettings, ControlSourceFiles
from report.os_kpi_pilot import ENTRY, REVIEW, SOURCE_REVIEW, SPB, TMN, UNSOLVED, SOLVED, topics
from report.os_kpi_special import cold_signal, service_signals
from report.os_kpi_reviews import MANUAL_COLUMN
from report.os_report import INTERVAL_ORDER, WEEKDAY_ORDER, get_hour_interval, get_interval_hours, get_weekday_name


def visible(rows):
    return [{k: v for k, v in row.items() if not k.startswith("_")} for row in rows]


def audit_entries(journals, chat_files, start, end):
    """Reuse the established Bitrix-to-journal check, once per city and only if both sources exist."""
    rows, attention, notes = [], [], []
    for city in (SPB, TMN):
        if not (journals.get(city) and chat_files.get(city)):
            notes.append(f"{city}: сверка внесения требует журнал ОС и выгрузку Битрикса.")
            continue
        main = io.BytesIO(journals[city])
        chat = io.BytesIO(chat_files[city])
        inputs = ControlSourceFiles(main_spb=main, chat_spb=chat) if city == SPB else ControlSourceFiles(
            main_tmn=main, chat_tmn=chat)
        result = build_complaints_control_report(ControlReportRequest(
            files=inputs, settings=ControlSettings(use_period=True, date_start=start, date_end=end)))
        if not result.success or result.data is None:
            notes.append(f"{city}: не удалось провести сверку внесения по Битриксу и журналу ОС.")
            continue
        for row in result.data.comparison.to_dict("records"):
            category = str(row.get("Категория жалобы") or "")
            if not category or "опоздан" in category.lower() or "логист" in category.lower():
                continue
            text = str(row.get("Суть обращения") or "")
            if (cold_signal(text) or service_signals(text)) and not (topics(text) - {"Опоздание"}):
                continue
            stat = row["Статус"]
            if stat not in {cc.STATUS_NOT_ENTERED, cc.STATUS_PROBABLE, cc.STATUS_NO_KEYS, cc.STATUS_RESTAURANT_CONFLICT}:
                continue
            rows.append({"Город": city, **row,
                         "Проверка": "Ошибка" if stat == cc.STATUS_NOT_ENTERED else "Нужно сверить"})
        for row in result.data.attention.to_dict("records"):
            attention.append({"Город": city, **row})
        for warning in result.warnings:
            # When invoking the standalone checker city by city, its expected
            # warning about the other city's absent pair is irrelevant.
            if "не загружен" not in warning.lower():
                notes.append(f"{city}: {warning}")
    return rows, attention, notes


def row_ref(value):
    match = re.search(r"(?:передача:\s*)?(\d+)", str(value or ""))
    return match[1] if match else ""


def add_confirmed_bitrix_cases(cases, entries, totals, operators):
    """Add verified new cases from Bitrix without counting uncertain repeats."""
    new_cases = []
    for r in entries:
        author = OS_BITRIX_AUTHORS.get(r["Сотрудник"], "")
        if r["Проверка"] != "Ошибка" or not author:
            continue
        city = r["Город"]
        phone = normalize_phone(r["Телефон Гостя"])
        ref = row_ref(r.get("Записи CSV"))
        try:
            day = date.fromisoformat(str(r["Дата"])[:10])
        except ValueError:
            continue
        if not (phone and ref):
            continue
        already_possible = any(
            x["Город"] == city and (
                row_ref(x.get("Записи CSV Битрикса")) == ref or
                (normalize_phone(x.get("Телефон гостя")) == phone and
                 abs((date.fromisoformat(x["Дата"]) - day).days) <= 1))
            for x in (*cases, *new_cases))
        if already_possible:
            continue
        digest = hashlib.sha256(str(r["Ключ"]).encode("utf-8")).hexdigest()[:20]
        rest = re.search(r"(?:№|#)\s*(\d{1,2})\b", str(r.get("Ресторан") or ""))
        new_cases.append({
            "Тикет": None, "Город": city, "Ресторан №": int(rest[1]) if rest else None, "Дата": day.isoformat(),
            "Сотрудник": author, "Категория": r["Категория жалобы"], "Телефон гостя": "+" + phone,
            "Суть": r["Суть обращения"], "Канал": "Битрикс", "Итог": REVIEW,
            "Почему": "Подтверждена жалоба в Битриксе, в журнале ОС не найдена",
            "Компенсация подтверждена": "", "Строка журнала ОС": None,
            "Жалоба в отчёте": "Да", "Битрикс": "Передано в ресторан",
            "Записи CSV Битрикса": "передача: " + ref,
            "_transferred": True, "_case_key": f"bitrix:{digest}",
        })
        totals["complaints"] += 1
        totals["transferred"] += 1
        for operator in operators:
            if operator["Сотрудник"] == author:
                operator["Жалоб"] += 1
                operator["Передано в ресторан"] += 1
    return cases + new_cases


def problems(cases, entries):
    """The leader's resolution export contains actionable exceptions only."""
    registered = defaultdict(list)
    for row in entries:
        ref = row_ref(row.get("Записи CSV"))
        if ref:
            registered[row["Город"], ref].append(row)
    result, claimed = [], set()
    for r in cases:
        state, manual = r["Итог"], r.get(MANUAL_COLUMN, "")
        if state not in {UNSOLVED, ENTRY, REVIEW, SOURCE_REVIEW}:
            continue
        if r["Жалоба в отчёте"] != "Да" and not (state == REVIEW and "нескольким тикетам" in r["Почему"]):
            continue
        if manual in {"Не жалоба", "Обработано корректно"}:
            continue
        ref = row_ref(r.get("Записи CSV Битрикса"))
        matched = registered.get((r["Город"], ref), ()) if ref else ()
        confirmed_missing = (not r.get("Строка журнала ОС") and len(matched) == 1
                             and matched[0]["Проверка"] == "Ошибка")
        if confirmed_missing:
            claimed.add(matched[0]["Ключ"])
        explicit_fault = manual in {"Не внесена жалоба", "Нет компенсации Гостю", "Компенсация не внесена"}
        confirmed_unfinished = state == UNSOLVED and (r["Канал"] == "Форма обратной связи"
                                or r["Почему"] == "Ни решения в журнале, ни предложения в CRM не найдено")
        confirmed_omission = state == ENTRY and bool(r.get("Строка журнала ОС"))
        flag = "Ошибка" if (explicit_fault or confirmed_missing or confirmed_unfinished or confirmed_omission) else "Нужно сверить"
        result.append({"Проверка": flag, **visible([r])[0],
                       "Почему": "Не внесена жалоба: подтверждено сверкой Битрикса с журналом ОС"
                       if confirmed_missing else r["Почему"]})
    for r in entries:
        if r.get("Ключ") in claimed:
            continue
        ref = row_ref(r.get("Записи CSV"))
        if ref and any(x["Город"] == r["Город"] and row_ref(x.get("Записи CSV Битрикса")) == ref for x in result):
            continue
        # Legacy «Тикеты» may actually hold an order reference, not a CRM ticket.
        ref_text = str(r.get("Тикеты") or "")
        numbers = re.findall(r"(?<!\d)(?:тикет|обращение)\s*№?\s*(\d{6,9})(?!\d)", ref_text, re.I)
        ticket = ", ".join(numbers) if numbers else (ref_text if re.fullmatch(r"\d{6,9}", ref_text) else "")
        result.append({"Проверка": r["Проверка"], "Тикет": ticket, "Ссылка из Битрикса": ref_text if not ticket else "",
                       "Город": r["Город"], "Ресторан №": r["Ресторан"], "Дата": r["Дата"],
                       "Канал": "Битрикс", "Телефон гостя": r["Телефон Гостя"], "Категория": r["Категория жалобы"],
                       "Сотрудник": OS_BITRIX_AUTHORS.get(r["Сотрудник"], r["Сотрудник"]), "Суть": r["Суть обращения"],
                       "Итог": "Не внесена жалоба" if r["Проверка"] == "Ошибка" else "Требует проверки",
                       "Почему": r["Результат сверки"], "Записи CSV Битрикса": r.get("Записи CSV")})
    return sorted(result, key=lambda x: (x["Проверка"] != "Ошибка", str(x["Дата"]), str(x["Тикет"])))


def restaurant_cases(resolution):
    grouped = defaultdict(Counter)
    samples = defaultdict(set)
    for r in resolution:
        if r["Жалоба в отчёте"] != "Да":
            continue
        key = (r["Город"], str(r["Ресторан №"] if r["Ресторан №"] is not None else "Не указан"), r["Категория"])
        counts = grouped[key]
        counts["Жалоб"] += 1
        counts["В журнале ОС"] += r.get("Строка журнала ОС") is not None
        counts["Заполнено «Решение»"] += bool(r.get("_journal_solution"))
        counts["Передача подтверждена"] += bool(r.get("_transferred"))
        counts["Решены по правилам отчёта"] += r["Итог"] == SOLVED
        if r.get("Тикет"):
            samples[key].add(str(r["Тикет"]))
    return [{"Город": city, "Ресторан №": rest, "Категория": cat, **counts,
             "Тикеты": ", ".join(sorted(samples[(city, rest, cat)]))}
            for (city, rest, cat), counts in sorted(grouped.items())]


def workload(speed, details):
    events = details["load_messages"]
    dates = (details["start"] + timedelta(days=n) for n in range((details["end"] - details["start"]).days + 1))
    date_counts = Counter((ts.date(), role) for _, _, ts, role in events)
    new = Counter(row["Дата"] for row in speed)
    average_waits = defaultdict(list)
    for w in details["waits"]:
        if w["Ответ, МСК"] != "—" and w["Ответ, МСК"]:
            average_waits[w["Начало ожидания, МСК"][:10]].append(w["Ожидание, мин"])
    answers_day = defaultdict(set)
    for _, _, ts, role in events:
        if role not in {"Форма", "Гость"}:
            answers_day[ts.date()].add(role)
    daily, joint = [], []
    for day in dates:
        avg = average_waits[day.isoformat()]
        daily.append({"Дата": day.isoformat(), "День недели": get_weekday_name(day),
                      "Обращений": new[day.isoformat()], "Сообщений гостей": date_counts[day, "Гость"],
                      "Форм обратной связи": date_counts[day, "Форма"],
                      "Ответов ОС": sum(date_counts[day, n] for n in answers_day[day]),
                      "Среднее ожидание, мин": round(sum(avg) / len(avg), 2) if avg else None})
        if len(answers_day[day]) > 1:
            joint.append({"Дата": day.isoformat(), "Сотрудники": ", ".join(sorted(answers_day[day]))})
    guest_times = [ts for _, _, ts, role in events if role == "Гость"]
    h = Counter(get_hour_interval(ts.hour) for ts in guest_times)
    work_days = {ts.date() - timedelta(days=ts.hour < 2) for ts in guest_times}
    week = Counter(get_weekday_name(ts.date() - timedelta(days=ts.hour < 2)) for ts in guest_times)
    hourly = [{"Интервал": name, "Сообщений": h[name],
               "Сообщений/час": round(h[name] / get_interval_hours(name), 2),
               "Сообщений/час/день": round(h[name] / (get_interval_hours(name) * len(work_days)), 2) if work_days else 0}
              for name in INTERVAL_ORDER]
    weekdays = [{"День недели": day, "Сообщений": week[day]} for day in WEEKDAY_ORDER]
    return daily, hourly, weekdays, joint


def coverage_tables(details, source_gaps, limits, journal_notes, bitrix_notes, audit_notes, bitrix_warnings):
    attention = []
    for (city, ticket), attrs in details["card_notes"].items():
        for key, desc in (("Эскалация", "Возможное обращение в надзорные органы"),
                          ("Брань", "Брань или оскорбление в сообщении Гостя")):
            if attrs[key]:
                attention.append({"Город": city, "Тикет": ticket, "Ресторан №": attrs["Ресторан №"],
                                  "Тема": desc, "Канал": attrs["Канал"]})
    missing = [{"Город": loc, "Причина": reason, "Записей": count}
               for (loc, reason), count in sorted(source_gaps.items())]
    for loc, note in journal_notes.items():
        if note:
            missing.append({"Город": loc, "Причина": note})
    for loc, note in bitrix_notes.items():
        missing.append({"Город": loc, "Причина": f"Битрикс: {note}"})
    if not details["complete"]:
        missing.append({"Причина": "CRM пометила выгрузку как неполную. Скорость по неподтверждённым чатам не считаем."})
    if details["excluded"]:
        missing.append({"Причина": "Выгрузка CRM исключила карточки вне области ОС", "Записей": details["excluded"]})
    if limits.get("incomplete"):
        missing.append({"Причина": "Чаты с неполной историей", "Записей": limits["incomplete"]})
    if limits.get("other_channels"):
        missing.append({"Причина": "Формы и другие каналы вне расчёта скорости", "Записей": limits["other_channels"]})
    missing.extend({"Причина": note} for note in dict.fromkeys(details["coverage"] + audit_notes + bitrix_warnings))
    return missing, attention


def personal_sections(name, speed, operators, delays, details, problems_rows, cases, *,
                      insertion_rows=(), solved_rows=()):
    row = next(r for r in operators if r["Сотрудник"] == name)
    metrics = [{"Показатель": key, "Значение": val} for key, val in row.items() if key != "Сотрудник"]
    personal_speed = [{**visible([r])[0], "Ресторан №": details["card_notes"][r["Город"], r["Тикет"]]["Ресторан №"]}
                      for r in speed if name in details["participants"].get((r["Город"], r["Тикет"]), set())]
    chosen = [r for r in problems_rows if r.get("Сотрудник") == name]
    return (("Мои показатели", metrics), ("Мои обращения", personal_speed),
            ("Без ответа", [r for r in details["unanswered"] if r["Оператор"] == name]),
            ("Ответы дольше 10 мин", [r for r in delays if r["Оператор"] == name]), ("Решённость", chosen),
            ("Решённые жалобы", [r for r in solved_rows if r.get("Сотрудник") == name]),
            ("Проверка внесения", [r for r in insertion_rows if r.get("Сотрудник") == name
                                  or OS_BITRIX_AUTHORS.get(r.get("Сотрудник")) == name]))
