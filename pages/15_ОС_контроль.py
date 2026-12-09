"""Unified OS control: CRM, journal and restaurant chats."""
from site_access import require_access
require_access()
import hashlib
import json
import sqlite3
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from time import monotonic

import pandas as pd
import streamlit as st

st.set_page_config(page_title="ОС контроль", page_icon="📊", layout="wide")

from report.os_control_complaints.gsheets import fetch_main_table
from report.os_kpi_pilot import (
    CHANNEL_SKIPPED, CITIES, ENTRY, INCOMPLETE, NO_WAIT,
    REVIEW, SOLVED, SPB, TMN, UNSOLVED, build_pilot, read_journal, summarize_speed,
)

from report.os_kpi_excel import download
from report.os_kpi_learning import TEMPLATES, apply_exclusions, eligible_template
from report.os_kpi_storage import read_snapshot, save_review, save_reviews, set_rule
from report.os_kpi_outcomes import GUEST_STATES, entry_extras, guest_outcome, guest_rows, update_guest_counts
from report.os_kpi_sections import (
    add_confirmed_bitrix_cases, audit_entries, coverage_tables, personal_sections, restaurant_cases, visible, workload,
)
from report.os_kpi_reviews import (
    MANUAL_COLUMN, OUTCOMES, QUEUES, REVIEW_GUIDE, evidence, identity,
    split_review_rows,
)


JOURNAL_KEYS = {SPB: "СПб", TMN: "Тюмень"}


def fetch_live_journal(city):
    raw = fetch_main_table(JOURNAL_KEYS[city], timeout=15, retries=2).getvalue()
    # Check each Google source independently. Missing Tyumen phone is handled
    # by the normal resolution rules, not treated as a failed download.
    read_journal(raw, city)
    return raw


def resolve_journals(cities, uploads):
    # Store only in this browser session; do not share workbook bytes through
    # a cache across visitors. Cache only successful reads for a short time.
    now = monotonic()
    cache = st.session_state.setdefault("os_kpi_google_cache", {})
    data, errors, to_fetch = {}, set(), []
    for city in cities:
        upload = uploads.get(city)
        if upload is not None:
            data[city] = upload.getvalue()
        elif city in cache and now - cache[city][0] < 300:
            data[city] = cache[city][1]
        else:
            to_fetch.append(city)
    if to_fetch:
        with ThreadPoolExecutor(max_workers=len(to_fetch)) as pool:
            jobs = {city: pool.submit(fetch_live_journal, city) for city in to_fetch}
            for city, job in jobs.items():
                try:
                    data[city] = job.result()
                except Exception:
                    errors.add(city)
                else:
                    cache[city] = (monotonic(), data[city])
    return data, errors


def fmt(value):
    return "—" if value is None else f"{value:.1f}".replace(".", ",")


def visible_speed(rows):
    return [{key: value for key, value in row.items() if not key.startswith("_")} for row in rows]


def employee_sheet(operators):
    metrics = list(dict.fromkeys(key for operator in operators for key in operator if key != "Сотрудник"))
    return [{"Показатель": metric, **{operator["Сотрудник"]: operator.get(metric)
                                      for operator in operators}} for metric in metrics]


def show_employees(operators):
    if not operators:
        st.info("Нет показателей за выбранный период.")
        return
    groups = {
        "Нагрузка": ("Обращений", "Первых ответов", "Последующих ответов"),
        "Скорость ответа": ("Среднее время ответа, мин", "Среднее время первого ответа, мин",
                            "Среднее ожидание следующего ответа, мин", "Из них ≤10 мин",
                            "Ответ дольше 10 мин (обращений)", "Без ответа"),
        "Жалобы": ("Жалоб", "Передано в ресторан", "Решено", "Решены"),
    }
    by_metric = {row["Показатель"]: row for row in employee_sheet(operators)}
    # Older sheets contain both resolution fields. The website displays the
    # final (guest outcome) count once.
    if "Решены" in by_metric:
        by_metric.pop("Решено", None)
    titles = {"Среднее ожидание следующего ответа, мин": "Среднее время повторного ответа, мин",
              "Из них ≤10 мин": "Первых ответов ≤10 мин",
              "Решены": "Решённые жалобы"}
    rows, separators = [], []
    names = [entry["Сотрудник"] for entry in operators]
    for group, metrics in groups.items():
        separators.append(len(rows))
        rows.append({"Показатель": group, **dict.fromkeys(names, "")})
        for metric in metrics:
            if metric not in by_metric:
                continue
            row = by_metric.pop(metric)
            rows.append({"Показатель": titles.get(metric, metric), **{
                name: (fmt(row[name]) if metric.startswith("Среднее") else
                       str(row[name]) if row[name] is not None else "—") for name in names}})
    for metric, row in by_metric.items():
        rows.append({"Показатель": metric, **{name: str(row[name]) if row[name] is not None else "—" for name in names}})
    styled = pd.DataFrame(rows).style.apply(
        lambda row: ["background-color: #e4eee6; color: #284531; font-weight: bold"] * len(row)
        if row.name in separators else
        ["background-color: #f3f6f3; color: #223b2a" if row.name % 2 == 0 else ""] * len(row), axis=1)
    st.dataframe(styled, hide_index=True, height=35 * (len(rows) + 1) + 4,
                 column_config={"Показатель": st.column_config.TextColumn(width="large", pinned=True),
                                **{name: st.column_config.TextColumn(width="medium") for name in names}})
    st.caption("СПб и Тюмень вместе. Время ответа показано в рабочих минутах.")


def render_learning(states, hidden, writable):
    with st.expander("Правила «Не жалоба»"):
        st.caption("Три разных тикета в трёх отчётных периодах дают предложение, а не включают правило. "
                   "Исключаем только однозначные запросы. Смешанный запрос или подтверждение из другого источника "
                   "не скрываем. Правила сохраняются между запусками отчёта.")
        if not states:
            st.info("Подтверждённых примеров пока нет.")
        for key, state in states.items():
            label = TEMPLATES[key][0]
            st.markdown(f"**{label}**")
            st.caption(f"Тикетов: {len(state['examples'])}. Разных периодов: {state['periods']} из 3. "
                       + ("Правило включено." if state["active"] else "Правило не применяется."))
            if state["examples"]:
                st.dataframe(pd.DataFrame([
                    {"Город": city, "Тикет": ticket, "Период": f"{start} — {end}"}
                    for city, ticket, start, end in state["examples"]
                ]), hide_index=True)
            change = None
            if writable and state["approved"]:
                if st.button("Отключить правило", key="learn_off_" + key):
                    change = False
            elif writable and state["periods"] >= 3:
                if st.button("Подтвердить и включить правило", key="learn_on_" + key):
                    change = True
            if change is not None:
                try:
                    saved = set_rule(key, change, require_postgres=True)
                except (OSError, sqlite3.Error):
                    saved = False
                if saved:
                    st.rerun()
                st.error("Не удалось изменить правило. Проверь, что остаются три подтверждённых периода.")
        if hidden:
            st.markdown("**Исключены из решённости за этот период**")
            st.caption("Эти обращения остаются на вкладке «Все тикеты». Чтобы вернуть их в разбор, отключи правило.")
            st.dataframe(pd.DataFrame([
                {"Город": city, "Тикет": ticket, "Правило": label}
                for (city, ticket), label in sorted(hidden.items())
            ]), hide_index=True)


def show_rows(rows, empty="Нет записей за выбранный период."):
    if rows:
        frame = pd.DataFrame(rows)
        for col in ("Тикет", "Ресторан №"):
            if col in frame and frame[col].dtype == "object":
                frame[col] = frame[col].astype("string")
        st.dataframe(frame, hide_index=True)
    else:
        st.info(empty)



def review_table(rows, key, editable=False, *, period=None):
    cols = ("Тикет", "Дата", "Город", "Ресторан №", "Телефон гостя", "Канал", "Категория", "Суть",
            "Строка журнала ОС", "Итог", "Почему", MANUAL_COLUMN)
    per_page = 25
    pages = (len(rows) + per_page - 1) // per_page
    page = st.selectbox("Страница", range(1, pages + 1), key=f"{key}_{pages}") if pages > 1 else 1
    start = (page - 1) * per_page
    shown = rows[start:start + per_page]
    frame = pd.DataFrame(shown, columns=cols)
    configs = {"Тикет": st.column_config.NumberColumn(format="%d")}
    if editable:
        templates = [TEMPLATES.get(eligible_template(row), ("",))[0] for row in shown]
        if any(templates):
            column = "Шаблон для правила"
            frame[column] = templates
            cols = (*cols, column)
            configs[column] = st.column_config.TextColumn(help="Отметка «Не жалоба» станет примером для этого правила.")
        # Keep the draft tied to the exact visible ticket order and evidence.
        snapshot = [(identity(row), evidence(row)) for row in shown]
        version = hashlib.sha256(repr(snapshot).encode("utf-8")).hexdigest()
        form_key = f"kpi_inline_{version}"
        frame["Почему"] = [f'{r["Почему"]}. {r[MANUAL_COLUMN]}' if r[MANUAL_COLUMN] else r["Почему"]
                          for r in shown]
        frame[MANUAL_COLUMN] = pd.Series([None] * len(shown), dtype="string")
        configs[MANUAL_COLUMN] = st.column_config.SelectboxColumn(
            MANUAL_COLUMN, options=OUTCOMES, width="large", pinned=True,
            help="Дважды нажми на ячейку, чтобы выбрать итог ручной проверки.",
        )
        st.caption("Дважды нажми на ячейку «Ручной разбор», выбери оценку работы сотрудника и нажми «Сохранить итоги».")
        with st.form(form_key, border=False):
            edited = st.data_editor(frame, key=f"{form_key}_grid", hide_index=True, num_rows="fixed",
                                    disabled=[name for name in cols if name != MANUAL_COLUMN],
                                    column_config=configs)
            submitted = st.form_submit_button("Сохранить итоги")
        if submitted:
            updates = [(row, outcome) for row, outcome in zip(shown, edited[MANUAL_COLUMN])
                       if isinstance(outcome, str) and outcome in OUTCOMES]
            if not updates:
                st.info("Сначала выбери итог хотя бы в одной строке.")
            else:
                try:
                    save_reviews(updates, period=period, require_postgres=True)
                except (OSError, sqlite3.Error):
                    st.error("Итоги не удалось сохранить. Отметки в очереди не изменились.")
                else:
                    st.session_state["kpi_review_notice"] = f"Сохранено итогов: {len(updates)}."
                    st.rerun()
    else:
        st.dataframe(frame, hide_index=True, column_config=configs)
    st.caption(f"Показано {start + 1}–{min(start + per_page, len(rows))} из {len(rows)}.")


def reopen_review(rows):
    if not rows:
        return
    by_id = {identity(row): row for row in rows}
    with st.form("os_kpi_undo_review", clear_on_submit=True):
        ticket = st.selectbox("Тикет", list(by_id), index=None, placeholder="Введи номер тикета",
                              format_func=lambda value: (
                                  f'{by_id[value]["Тикет"] or "журнал ОС"} · {value[0]} · '
                                  f'{by_id[value].get("Суть") or by_id[value].get("Категория", "")}'
                              ))
        submitted = st.form_submit_button("Вернуть в очередь")
    if submitted:
        if ticket is None:
            st.warning("Выбери тикет.")
            return
        try:
            save_review(by_id[ticket], None, require_postgres=True)
        except (OSError, sqlite3.Error):
            st.error("Не удалось вернуть тикет в очередь.")
            return
        st.session_state["kpi_review_notice"] = "Тикет возвращён в очередь."
        st.rerun()


def render_review_queues(queues, reviewed, source_gaps, writable, period):
    notice = st.session_state.pop("kpi_review_notice", None)
    if notice:
        st.success(notice)
    st.markdown("#### Очереди")
    descriptions = {
        "Отработать": "Нет подтверждённого решения или предложения компенсации.",
        "Внести в журнал": "Компенсацию предложили, но заполненное решение в журнале не нашли.",
        "Сверить": "Нужно проверить совпадение записи или подтверждение компенсации.",
    }
    queue = st.radio("Что разобрать", tuple(queues), horizontal=True,
                     format_func=lambda name: f"{name} · {len(queues[name])}")
    st.caption(descriptions[queue] + " Сначала старые тикеты.")
    if queues[queue] and writable:
        with st.expander("Как выбрать статус"):
            for label, meaning in REVIEW_GUIDE.items():
                st.markdown(f"**{label}.** {meaning}")
            st.caption("Если данных пока не хватает для оценки, оставь ячейку пустой.")
    if queues[queue]:
        review_table(queues[queue], "os_kpi_active_page", editable=writable, period=period)
    else:
        st.info("В этой очереди нет тикетов за выбранные даты.")
    if reviewed:
        with st.expander(f"Уже разобрано ({len(reviewed)})"):
            review_table(reviewed, "os_kpi_reviewed_page")
            if writable:
                active_if_reopened = [r for r in reviewed if r["Итог"] in QUEUES.values()]
                reopen_review(active_if_reopened)
    if source_gaps:
        with st.expander(f"Не хватает данных ({sum(source_gaps.values())})"):
            st.caption("Это ограничения исходных данных, а не список тикетов для ручной проверки.")
            st.dataframe(pd.DataFrame([
                {"Город": city, "Почему": reason, "Тикетов": count}
                for (city, reason), count in sorted(source_gaps.items())
            ]), hide_index=True)
    st.caption("Ручной итог сохраняется между запусками и не меняет автоматический KPI. "
               "Если основание для проверки изменится, тикет может вернуться в очередь.")


def render():
    st.title("ОС контроль")
    st.caption("Санкт-Петербург и Тюмень в одном отчёте. Расчёт без ИИ.")
    crm = st.file_uploader("Выгрузка CRM (JSON)", type=["json"])
    if not crm:
        st.info("Загрузи выгрузку CRM. Журналы ОС за выбранный период отчёт сам прочитает из Google Таблиц.")
        return
    raw = crm.getvalue()
    try:
        period = json.loads(raw.decode("utf-8-sig"))["period"]
        first = date.fromisoformat(period["from"][:10])
        last = date.fromisoformat(period["to_inclusive"][:10])
    except (ValueError, KeyError, TypeError, UnicodeError):
        st.error("Не удалось прочитать период из JSON выгрузки CRM.")
        return
    period_ui = st.date_input("Отчётный период", value=(first, last), min_value=first, max_value=last,
                              key=f"pilot_dates_{first}_{last}", format="DD.MM.YYYY")
    if not isinstance(period_ui, (list, tuple)) or len(period_ui) != 2:
        st.info("Укажи начало и конец периода.")
        return
    cities = CITIES
    st.caption("Показатели сотрудников считаем по обоим городам вместе. Город остаётся в строках тикетов.")
    uploads, coverage = {}, {}
    with st.expander("Журналы ОС для проверки решённости"):
        st.caption("По умолчанию берём журналы СПб и Тюмени напрямую из Google Таблиц. "
                   "Читаем только выбранные города, таблицы не меняем.")
        if st.button("Обновить журналы из Google", key="os_kpi_journal_refresh"):
            st.session_state.pop("os_kpi_google_cache", None)
        manual = st.checkbox("Загрузить резервный XLSX", key="os_kpi_journal_manual")
        labels = {SPB: "Санкт-Петербург: «ОС и компенсации»", TMN: "Тюмень: «Обратная связь Тюмень»"}
        for city in cities:
            if manual:
                uploads[city] = st.file_uploader(f"{labels[city]} (XLSX)", type=["xlsx"],
                                                key=f"os_kpi_journal_file_{city}")
            coverage[city] = st.checkbox(f"Журнал {JOURNAL_KEYS[city]}: все обращения за выбранные даты внесены",
                                         key=f"os_kpi_coverage_{city}_{period_ui[0]}_{period_ui[1]}")
        st.caption("Отметь полноту, только если все обращения за этот период внесены. "
                   "Без отметки отчёт находит совпадения, но не считает отсутствие записи ошибкой.")
        if manual:
            st.caption("XLSX заменяет Google Таблицу только для города, для которого загружен файл.")
    with st.expander("Выгрузки Битрикса: переписка с ресторанами"):
        chat_spb = st.file_uploader("Санкт-Петербург: «Обратная связь Гости» (CSV)", type=["csv"])
        chat_tmn = st.file_uploader("Тюмень: «Гости ОС Тюмень» (CSV)", type=["csv"])
        st.caption("Необязательно для скорости. Нужны сообщения за отчётный период и, если возможно, "
                   "за следующие два дня, чтобы сверить ответы ресторанов по переданным жалобам.")
    if not st.toggle("Показать расчёт", key="os_kpi_pilot_show"):
        return
    details = {}
    chat_files = {SPB: chat_spb.getvalue() if chat_spb else None, TMN: chat_tmn.getvalue() if chat_tmn else None}
    try:
        with st.spinner("Сверяю сообщения и журналы…"):
            journals, journal_errors = resolve_journals(cities, uploads)
            (speed, resolution, limitations, operators, delays, farewell, restaurant_rows, journal_notes,
             complaint_counts, has_bitrix, bitrix_notes, bitrix_warnings) = build_pilot(
                raw, journals.get(SPB), *period_ui, journal_covers_period=coverage.get(SPB, False),
                tmn_journal_bytes=journals.get(TMN), tmn_covers_period=coverage.get(TMN, False),
                bitrix_spb=chat_files[SPB], bitrix_tmn=chat_files[TMN], details=details,
            )
    except ValueError as exc:
        message = str(exc)
        st.error(message if message.startswith(("В Excel", "В журнале", "Выбранные даты", "В выгрузке", "Начало периода"))
                 else "Не удалось прочитать данные. Проверь форматы файлов.")
        return
    except Exception:
        st.error("Не удалось прочитать данные. Проверь форматы файлов.")
        return

    for city in cities:
        if city in journal_errors:
            st.warning(f"{city}: не удалось прочитать журнал из Google Таблиц. "
                       "Проверь доступ, обнови журналы или приложи XLSX в разделе «Журналы ОС». "
                       "Скорость ответа можно проверить и без журнала.")
        elif city in journals:
            source = "из XLSX" if uploads.get(city) is not None else "из Google Таблиц"
            st.caption(f"{city}: журнал загружен {source}.")

    reviews_readable = True
    try:
        reviews, learning = read_snapshot(require_postgres=True)
    except (OSError, sqlite3.Error):
        reviews, learning, reviews_readable = {}, {}, False
    with st.spinner("Проверяю внесение по Битриксу и журналу ОС…"):
        audit, chat_attention, audit_notes = audit_entries(journals, chat_files, *period_ui)
    resolution = add_confirmed_bitrix_cases(resolution, audit, complaint_counts, operators)
    _, _, _, annotated = split_review_rows(resolution, reviews)
    exported_resolution, hidden = apply_exclusions(annotated, learning)
    queues, reviewed, source_gaps, _ = split_review_rows(resolution, reviews, hidden)
    for r in exported_resolution:
        if r.get("_auto_excluded") and r["Жалоба в отчёте"] == "Да":
            complaint_counts["complaints"] -= 1
            for operator in operators:
                if operator["Сотрудник"] == r["Сотрудник"]:
                    operator["Жалоб"] -= 1
    if hidden:
        for r in speed:
            pattern = hidden.get((r["Город"], r["Тикет"]))
            if pattern:
                r["Исключение из решённости"] = pattern
    outcomes = guest_rows(exported_resolution)
    problem_rows = [r for r in outcomes if r["Итог"] != SOLVED]
    solved_rows = [r for r in outcomes if r["Итог"] == SOLVED]
    insertion_rows = ([{k: v for k, v in r.items() if k != "Ключ"} for r in audit]
                      + entry_extras(exported_resolution))
    for row in insertion_rows:
        if row.get("Дата") is not None:
            row["Дата"] = str(row["Дата"])[:10]
    insertion_rows.sort(key=lambda r: (r["Проверка"] != "Ошибка", str(r.get("Дата", ""))))
    update_guest_counts(outcomes, complaint_counts, operators)
    restaurants = restaurant_cases([{**r, "Итог": guest_outcome(r)[0]} for r in exported_resolution
                                    if r.get(MANUAL_COLUMN) != "Не жалоба"])
    daily, hourly, weekday, joint = workload(speed, details)
    coverage_rows, attention = coverage_tables(
        details, source_gaps, limitations, journal_notes, bitrix_notes, audit_notes, bitrix_warnings)
    dashboard, all_tab, delay_tab, outcomes_tab, entry_tab, complaints_tab, load_tab, coverage_tab, restaurant_tab, cold_tab, service_tab = st.tabs(
        ["Дашборд", "Все тикеты", "Ответы дольше 10 мин", "Решённость", "Проверка внесения",
         "Жалобы и рестораны", "Нагрузка", "Полнота и внимание", "Заказ не доставлен",
         "Холодная пицца", "Требует решения"]
    )
    k = summarize_speed(speed)
    rate = 100 * k["on_time"] / k["eligible"] if k["eligible"] else None
    graded = farewell["total"]
    greeted = farewell["with_farewell"]
    farewell_rate = 100 * greeted / graded if graded else None
    headline = [
        {"Показатель": "Обращений", "Значение": len(speed), "Единица": "тикеты",
         "Комментарий": "Все тикеты за выбранный период и город, включая формы."},
        {"Показатель": "Среднее время ответа", "Значение": k["all_mean"], "Единица": "раб. мин",
         "Комментарий": "Среднее по всем полученным первым и повторным ответам. Ожидания без ответа не входят."},
        {"Показатель": "Среднее время первого ответа", "Значение": k["first_mean"], "Единица": "раб. мин"},
        {"Показатель": "Среднее время повторного ответа", "Значение": k["repeat_mean"], "Единица": "раб. мин"},
        {"Показатель": "Без ответа", "Значение": k["unanswered"], "Единица": "тикеты",
         "Комментарий": f"Первый ответ не получен: {k['unanswered_first']}. "
                        f"Повторный ответ не получен: {k['unanswered'] - k['unanswered_first']}. "
                        "Только чаты с полной историей на момент выгрузки."},
    ]
    sla = {"Показатель": "Первый ответ ≤10 рабочих мин",
           "Значение": round(rate, 2) if rate is not None else None,
           "Единица": "%", "Комментарий": f"В срок: {k['on_time']} из {k['eligible']}"}
    summary = headline + [sla,

        {"Показатель": "Тикетов для проверки прощания", "Значение": graded, "Комментарий": "Закрытые чаты с ответом ОС и полной историей"},
        {"Показатель": "Тикетов с прощанием", "Значение": greeted},
        {"Показатель": "Прощания", "Значение": round(farewell_rate, 2) if farewell_rate is not None else None, "Единица": "%"},
    ]
    complaints = [
        {"Показатель": "Жалобы", "Значение": complaint_counts["complaints"], "Единица": "жалобы",
         "Комментарий": "Разные проблемы из чатов, форм и журнала ОС; повторные сообщения не добавляют жалоб."},
        {"Показатель": "Переданы в ресторан",
         "Значение": complaint_counts["transferred"] if has_bitrix else None, "Единица": "жалобы",
         "Комментарий": "Только передачи, подтверждённые в загруженных CSV Битрикса."},
        {"Показатель": "Решённые", "Значение": complaint_counts["solved"], "Единица": "жалобы",
         "Комментарий": "Для формы итог берём из журнала; для чата нужно подтверждение выполненного решения."},
    ]
    with dashboard:
        st.subheader("За выбранный период")
        with st.container(key="os_dashboard_cards"):
            st.html("""<style>
            .st-key-os_dashboard_cards [data-testid="stMetric"] {
                height: 100%; background: color-mix(in srgb, #71916e 9%, transparent);
            }
            .st-key-os_dashboard_cards [data-testid="stMetricLabel"] p {
                white-space: normal; overflow-wrap: normal;
            }
            .st-key-os_dashboard_cards [data-testid="stMetricLabel"] {min-height: 3.2em;}
            </style>""")
            for col, row in zip(st.columns(5, vertical_alignment="top"), headline):
                value = row["Значение"]
                shown = ("—" if value is None else f"{fmt(value)} мин"
                         if row["Единица"] == "раб. мин" else str(value))
                col.metric(row["Показатель"], shown, help=row.get("Комментарий"), border=True)
        st.caption(f"Первый ответ ≤10 рабочих мин: **{fmt(rate) + '%' if rate is not None else '—'}** "
                   f"({k['on_time']} из {k['eligible']}). Рабочее окно ОС: 11:10–22:58 МСК.")
        st.subheader("Прощание")
        for col, label, value in zip(st.columns(3), ("Тикетов для проверки", "Попрощались", "Прощания, %"),
                                     (graded, greeted, f"{fmt(farewell_rate)}%" if farewell_rate is not None else "—")):
            col.metric(label, value)
        st.caption("Считаем закрытые чаты с полной историей и ответом сотрудника ОС. "
                   "Смотрим только последнее сообщение ОС. Открытые чаты и формы не входят.")
        st.subheader("Жалобы")
        for cols, metrics in ((st.columns(3), complaints[:3]), (st.columns(2), complaints[3:])):
            for col, metric in zip(cols, metrics):
                value = metric["Значение"]
                col.metric(metric["Показатель"], "—" if value is None else value, help=metric.get("Комментарий"))
        st.caption("1 тикет = 1 обращение. В одном тикете разные жалобы учитываем отдельно. "
                   "Опоздание или недоставка без другой жалобы сюда не входят.")
        st.subheader("Показатели сотрудников")
        show_employees([r for r in operators if r["Сотрудник"] in ("Женя", "Полина")])
        journal_limited = [location for location, note in journal_notes.items() if note]
        if journal_limited:
            st.caption("По журналам есть ограничения: " + ", ".join(journal_limited) + ". Подробнее на вкладке «Решённость».")
        if bitrix_notes:
            st.caption("Битрикс: " + "; ".join(f"{location}: {note}" for location, note in bitrix_notes.items()) + ".")
        for warning in bitrix_warnings:
            st.warning(warning)
        exclusions = (
            (CHANNEL_SKIPPED, "Формы и другие каналы, где нет сопоставимой переписки"),
            (NO_WAIT, "Чаты, где не нашли сообщения гостя, на которое нужен ответ"),
            (INCOMPLETE, "Чаты, выгруженные не полностью"),
        )
        if limitations:
            with st.expander("Какие тикеты не вошли в расчёт скорости"):
                for key, label in exclusions:
                    if limitations.get(key):
                        st.write(f"{label}: {limitations[key]}")
    with all_tab:
        st.caption("Все карточки выбранных городов и дат. По формам время не измеряем.")
        if speed:
            st.dataframe(pd.DataFrame(visible_speed(speed)), hide_index=True)
        else:
            st.info("За этот период тикетов нет.")
    with delay_tab:
        st.caption("Первые и повторные ответы. Порог строго больше 10 рабочих минут; в итогах считаем каждый тикет один раз.")
        st.metric("Ответ дольше 10 мин (обращений)", len({(r["Город"], r["Тикет"]) for r in delays}))
        show_rows(delays, "Ответов дольше 10 рабочих минут нет.")
        st.subheader("Обращения без ответа")
        st.caption("Только измеримые ожидания в чатах. В личном отчёте учитываем их, если в CRM указан ответственный сотрудник.")
        show_rows(details["unanswered"])
    with outcomes_tab:
        for location, note in journal_notes.items():
            if note:
                st.caption(f"{location}: {note}.")
        counts = Counter(r["Итог"] for r in outcomes)
        for col, label in zip(st.columns(len(GUEST_STATES)), GUEST_STATES):
            col.metric(label, counts[label])
        st.caption("Для чата предложение компенсации и передача в ресторан сами по себе не закрывают жалобу. "
                   "Для формы итог берём из поля «Решение» в журнале ОС.")
        selected = st.radio("Показать жалобы", ("Все открытые", *GUEST_STATES), horizontal=True)
        show_rows(problem_rows if selected == "Все открытые" else [r for r in outcomes if r["Итог"] == selected],
                  "Жалоб с таким итогом за выбранный период нет.")
        if not reviews_readable:
            st.warning("Не удалось прочитать ручные отметки и правила. Исключения не применены.")
        with st.expander("Ручной разбор"):
            render_review_queues(queues, reviewed, source_gaps, reviews_readable, period_ui)
        render_learning(learning, hidden, reviews_readable)
    with entry_tab:
        st.subheader("Проверка внесения в журнал ОС")
        st.caption("Это рабочая таблица, не показатель сотрудника. «Нужно сверить» не означает ошибку. "
                   "Подтверждённое решение Гостю не отменяется из-за ошибки внесения.")
        for note in audit_notes:
            st.caption(note)
        show_rows(insertion_rows, "Замечаний по доступным источникам нет.")
    with complaints_tab:
        st.subheader("Жалобы по ресторанам и категориям")
        show_rows(restaurants)
        with st.expander("Сверка жалоб по строкам"):
            show_rows(visible([r for r in exported_resolution if r["Жалоба в отчёте"] == "Да" and not r.get("_auto_excluded")]))
    with load_tab:
        st.subheader("Нагрузка")
        st.markdown("**По дням**")
        show_rows(daily)
        st.markdown("**По часам, МСК**")
        show_rows(hourly)
        if hourly:
            st.bar_chart(pd.DataFrame(hourly).set_index("Интервал")[["Сообщений/час/день"]])
        st.markdown("**По дням недели и совместная работа**")
        show_rows(weekday)
        show_rows(joint, "Дней с ответами обоих сотрудников нет.")
    with coverage_tab:
        st.subheader("Полнота источников")
        show_rows(coverage_rows)
        st.subheader("Требует внимания")
        show_rows(attention)
        if chat_attention:
            with st.expander("Технические случаи из Битрикса"):
                show_rows(chat_attention)
    with restaurant_tab:
        st.caption("Каждый тикет с явным сообщением о недоставке учитывается один раз. "
                   "Заказ мог быть доставлен позже.")
        if restaurant_rows:
            st.dataframe(pd.DataFrame(restaurant_rows), hide_index=True)
        else:
            st.info("Сообщений о недоставке за выбранные даты нет.")
    with cold_tab:
        st.caption("Отдельный список по сообщениям Гостей, не ошибка и не показатель сотрудника.")
        show_rows(details["cold"])
    with service_tab:
        st.caption("Сбои оплаты, сайта и промокодов, не жалобы на ресторан.")
        state = st.radio("Состояние", ("Требуют решения", "Решённые", "Все"), horizontal=True)
        show_rows([r for r in details["service"] if state == "Все" or
                   (r["Итог"] == "Решено") == (state == "Решённые")])
    if speed or resolution:
        label = f"{period_ui[0]:%d.%m.%Y}–{period_ui[1]:%d.%m.%Y}"
        mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        unanswered_ids = {(r["Город"], r["Тикет"]) for r in details["unanswered"]}
        complaints_unanswered = [r for r in problem_rows if (r["Город"], r["Тикет"]) in unanswered_ids]
        other_unresolved = [r for r in problem_rows if (r["Город"], r["Тикет"]) not in unanswered_ids]
        leader = (
            ("Дашборд", summary + complaints),
            ("По сотрудникам", employee_sheet(operators)),
            ("Скорость ответа", (("Ответы дольше 10 мин", delays),
                                 ("Обращения без ответа", details["unanswered"]))),
            ("Решённость жалоб", (("Жалобы без ответа", complaints_unanswered),
                                  ("Другие открытые жалобы", other_unresolved),
                                  ("Решённые жалобы", solved_rows))),
            ("Жалобы и рестораны", (("Жалобы по ресторанам и категориям", restaurants),
                                    ("Проверка внесения", insertion_rows))),
            ("Требует внимания", (("Заказ не доставлен", restaurant_rows), ("Холодная пицца", details["cold"]),
                                  ("Требует решения", details["service"]), ("Другие сигналы", attention),
                                  ("Сигналы Битрикса", chat_attention), ("Полнота источников", coverage_rows))),
            ("Нагрузка обращений", (("Нагрузка по часам, МСК", hourly), ("Нагрузка по дням", daily),
                                    ("Нагрузка по дням недели", weekday), ("Совместная работа", joint))),
            ("Все тикеты", visible_speed(speed)),
        )
        cols = st.columns(3)
        cols[0].download_button("Скачать общий Excel", download(leader, period_label=label), f"ОС контроль {label}.xlsx", mime)
        for col, person in zip(cols[1:], ("Женя", "Полина")):
            personal = personal_sections(person, speed, operators, delays, details, problem_rows, resolution,
                                        insertion_rows=insertion_rows, solved_rows=solved_rows)
            col.download_button(f"Скачать Excel: {person}", download(personal, period_label=label, person=person), f"ОС контроль {label} {person}.xlsx", mime)


if __name__ == "__main__":
    render()
