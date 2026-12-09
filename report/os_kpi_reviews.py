"""Local queue triage: keep human review separate from automatic KPIs."""
import hashlib
import json
import os
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

from report.os_kpi_pilot import ENTRY, REVIEW, SOURCE_REVIEW, UNSOLVED

QUEUES = {"Отработать": UNSOLVED, "Внести в журнал": ENTRY, "Сверить": REVIEW}
REVIEW_GUIDE = {
    "Не внесена жалоба": "Жалобу нужно было внести в журнал ОС, но записи нет.",
    "Нет компенсации Гостю": "Жалобу внесли, но Гостю не предложили и не предоставили компенсацию, хотя она требовалась.",
    "Не жалоба": "Обращение не относится к жалобам.",
    "Компенсация не внесена": "Гостю предложили или предоставили компенсацию, но в записи о жалобе её не указали.",
    "Обработано корректно": "Жалобу внесли и отработали по правилам; компенсацию, если она требовалась, зафиксировали.",
}
OUTCOMES = tuple(REVIEW_GUIDE)
# Keep prior reviews as recorded; an old status does not establish a new assessment.
_LEGACY_OUTCOMES = ("Решение подтверждено", "Запись в журнале внесена / исправлена",
                    "Проверка завершена, другой итог")
MANUAL_COLUMN = "Ручной разбор"


def review_path():
    root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share")
    return root / "otcheti-system" / "os_kpi_reviews.sqlite3"


def identity(row):
    return str(row["Город"]), row.get("_case_key") or int(row["Тикет"])


def evidence(row):
    # Skip Excel and CSV row positions: they can differ across periods.
    labels = ("Дата", "Ресторан №", "Итог", "Почему", "Компенсация подтверждена", "Жалоба в отчёте")
    payload = json.dumps([row.get(key) for key in labels], ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def read_reviews(path=None):
    target = review_path() if path is None else Path(path)
    if not target.is_file():
        return {}
    with closing(sqlite3.connect(target)) as db:
        present = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reviews'").fetchone()
        if not present:
            return {}
        return {(city, ticket): (stamp, result)
                for city, ticket, stamp, result in db.execute(
                    "SELECT city, ticket, evidence, outcome FROM reviews")
                if result in (*OUTCOMES, *_LEGACY_OUTCOMES)}


def save_reviews(updates, path=None, *, period=None):
    """Validate all updates before persisting the entire page in one transaction."""
    updates = list(updates)
    if not updates:
        return
    if any(row["Итог"] not in QUEUES.values() or value not in (*OUTCOMES, None)
           for row, value in updates):
        raise ValueError("Недопустимый результат ручного разбора.")
    from report.os_kpi_learning import init_learning, record_examples

    target = review_path() if path is None else Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(target)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS reviews (
            city TEXT NOT NULL, ticket INTEGER NOT NULL, evidence TEXT NOT NULL,
            outcome TEXT NOT NULL, PRIMARY KEY (city, ticket))""")
        db.executemany("DELETE FROM reviews WHERE city=? AND ticket=? AND evidence=?",
                       [(*identity(row), evidence(row)) for row, value in updates if value is None])
        db.executemany("""INSERT INTO reviews (city, ticket, evidence, outcome) VALUES (?, ?, ?, ?)
            ON CONFLICT(city, ticket) DO UPDATE SET evidence=excluded.evidence, outcome=excluded.outcome""",
                       [(*identity(row), evidence(row), value) for row, value in updates if value is not None])
        init_learning(db)
        record_examples(db, updates, period)


def save_review(row, outcome, path=None):
    save_reviews([(row, outcome)], path)


def split_review_rows(rows, reviews, exclusions=None):
    queues = {name: [] for name in QUEUES}
    reverse = {status: name for name, status in QUEUES.items()}
    reviewed, source_gaps, annotated = [], Counter(), []
    for row in rows:
        prior = reviews.get(identity(row))
        same = prior is not None and prior[0] == evidence(row)
        name = reverse.get(row["Итог"])
        mark = prior[1] if prior and (same or not name) else (
            "Данные изменились, нужна повторная проверка" if prior else "")
        shown = {**row, MANUAL_COLUMN: mark}
        annotated.append(shown)
        if prior and (same or not name):
            reviewed.append(shown)
        if name and not same and (row["Город"], row.get("Тикет")) not in (exclusions or {}):
            queues[name].append(shown)
        elif row["Итог"] == SOURCE_REVIEW:
            source_gaps[(row["Город"], row["Почему"])] += 1
    key = lambda row: (row["Дата"], row["Тикет"] is None, row["Тикет"] or 0, row.get("_case_key", ""))
    for queue in queues.values():
        queue.sort(key=key)
    reviewed.sort(key=key)
    return queues, reviewed, source_gaps, annotated
