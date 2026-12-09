"""Local durable manual review decisions, without raw guest identifiers.

Set OTCHETI_COMPLAINT_REVIEWS_DB to persistent storage when deploying.
The default .db file is ignored by Git. Decisions are invalidated whenever
matching evidence changes, including restaurant differences.
"""
from pathlib import Path
import hashlib
import json
import os
import sqlite3

VALID_DECISIONS = {'exact', 'probable', 'not_entered', 'exclude'}


def decision_id(key):
    return hashlib.sha256(key.encode('utf8')).hexdigest()


def fingerprint(row):
    fields = ['Ключ', 'Статус', 'Ресторан', 'Ресторан (по главной)',
              'Дата в главной', 'Категория (по главной)', 'Текст (по главной)',
              'Расхождение ресторана', 'Основание']
    payload = {field: str(row.get(field, '')) for field in fields}
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode('utf8')).hexdigest()


def default_path():
    return Path(os.environ.get('OTCHETI_COMPLAINT_REVIEWS_DB') or
                Path(__file__).resolve().parents[2] / 'data' / 'complaints_reviews.db')


def load_decisions(path=None):
    path = Path(path) if path is not None else default_path()
    if not path.exists():
        return {}
    with sqlite3.connect(path) as con:
        rows = con.execute('SELECT key_hash, fingerprint, decision FROM complaint_decisions').fetchall()
    return {key: {'fingerprint': evidence, 'decision': decision}
            for key, evidence, decision in rows if decision in VALID_DECISIONS}


def save_decisions(overrides, fingerprints, path=None):
    updates = [(decision_id(key), fingerprints[key], decision)
               for key, decision in overrides.items()
               if key in fingerprints and decision in VALID_DECISIONS]
    if not updates:
        return
    path = Path(path) if path is not None else default_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as con:
        con.execute('CREATE TABLE IF NOT EXISTS complaint_decisions ('
                    'key_hash TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, decision TEXT NOT NULL)')
        con.executemany('INSERT INTO complaint_decisions VALUES (?, ?, ?) '
                        'ON CONFLICT(key_hash) DO UPDATE SET fingerprint=excluded.fingerprint, '
                        'decision=excluded.decision', updates)
