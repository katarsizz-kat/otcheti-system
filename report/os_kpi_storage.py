"""Optional server-only PostgreSQL storage for OS review marks and rules."""
from contextlib import contextmanager
from datetime import date
import os
from pathlib import Path
import re

from report import os_kpi_learning as learning
from report import os_kpi_reviews as local

class StorageError(OSError):
    """Report a generic failure without a connection string or ticket data."""

def config(*, require_postgres=False):
    if not require_postgres and os.environ.get("OS_CONTROL_STORAGE") == "local":
        return None
    import streamlit as st
    try:
        settings = st.secrets.get("os_control_storage")
    except FileNotFoundError:
        settings = None
    if settings is None and not require_postgres and os.environ.get("OS_CONTROL_STORAGE") != "postgres":
        return None
    if not settings or not all(settings.get(k) for k in ("host", "user", "password")):
        raise StorageError("Incomplete OS control storage settings")
    host, user = str(settings["host"]), str(settings["user"])
    if not re.fullmatch(r"[a-z0-9-]+\.pooler\.supabase\.com", host) or not re.fullmatch(
        r"os_control_app\.[a-z0-9]{20}", user
    ):
        raise StorageError("Unexpected OS control connection endpoint")
    return host, user, str(settings["password"])

@contextmanager
def connection(settings):
    try:
        import psycopg
        with psycopg.connect(host=settings[0], user=settings[1], password=settings[2],
                             port=5432, dbname="postgres", connect_timeout=5,
                             sslmode="verify-full", sslrootcert=str(Path(__file__).with_name("supabase_root_2021.crt")),
                             options="-c statement_timeout=6000") as db:
            yield db
    except Exception:
        raise StorageError("OS control database transaction failed") from None

def _decoded(value):
    return int(value) if value.isascii() and value.isdigit() else value

def _state(db):
    votes, periods = {}, {}
    for key, city, ticket, start, end in db.execute(
        "SELECT template, city, ticket, period_start, period_end FROM os_control.exclusion_examples "
        "ORDER BY period_start, period_end, city, ticket"
    ):
        pair = start.isoformat(), end.isoformat()
        votes.setdefault(key, []).append((city, ticket, *pair))
        periods.setdefault(key, set()).add(pair)
    flags = dict(db.execute("SELECT template, active FROM os_control.exclusion_rules"))
    return {key: {"examples": votes.get(key, []), "periods": len(periods.get(key, ())),
                  "approved": bool(flags.get(key)),
                  "active": bool(flags.get(key)) and len(periods.get(key, ())) >= 3}
            for key in learning.TEMPLATES if key in votes or key in flags}

def read_snapshot(*, require_postgres=False):
    settings = config(require_postgres=require_postgres)
    if settings is None:
        return local.read_reviews(), learning.read_learning()
    with connection(settings) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        marks = {(city, _decoded(ticket)): (stamp, outcome)
                 for city, ticket, stamp, outcome in db.execute(
                     "SELECT city, ticket, evidence, outcome FROM os_control.reviews")
                 if outcome in (*local.OUTCOMES, *local._LEGACY_OUTCOMES)}
        return marks, _state(db)

def save_reviews(updates, *, period=None, require_postgres=False):
    updates = list(updates)
    settings = config(require_postgres=require_postgres)
    if settings is None:
        return local.save_reviews(updates, period=period)
    if any(row["Итог"] not in local.QUEUES.values() or value not in (*local.OUTCOMES, None)
           for row, value in updates):
        raise ValueError("Недопустимый результат ручного разбора.")
    if not updates:
        return
    if period is not None:
        period = tuple(date.fromisoformat(str(value)) for value in period)
    with connection(settings) as db:
        db.execute("SELECT pg_advisory_xact_lock(734952314)")
        for row, value in updates:
            city, case = local.identity(row)
            stamp = local.evidence(row)
            if value is None:
                deleted = db.execute(
                    "DELETE FROM os_control.reviews WHERE city=%s AND ticket=%s AND evidence=%s",
                    (city, str(case), stamp)).rowcount
                if not deleted:
                    continue
            else:
                db.execute(
                    "INSERT INTO os_control.reviews (city,ticket,evidence,outcome) VALUES (%s,%s,%s,%s) "
                    "ON CONFLICT(city,ticket) DO UPDATE SET evidence=excluded.evidence,outcome=excluded.outcome",
                    (city, str(case), stamp, value))
            ticket = row.get("Тикет")
            if not ticket or row.get("_case_key"):
                continue
            key = learning.eligible_template(row)
            if value != "Не жалоба" or not key:
                db.execute("DELETE FROM os_control.exclusion_examples WHERE city=%s AND ticket=%s",
                           (city, ticket))
            elif period:
                db.execute("DELETE FROM os_control.exclusion_examples "
                           "WHERE city=%s AND ticket=%s AND template<>%s", (city, ticket, key))
                db.execute("INSERT INTO os_control.exclusion_examples "
                           "(template, city, ticket, period_start, period_end) VALUES (%s,%s,%s,%s,%s) "
                           "ON CONFLICT(city,ticket) DO NOTHING", (key, city, ticket, *period))

def save_review(row, outcome, *, require_postgres=False):
    save_reviews([(row, outcome)], require_postgres=require_postgres)

def set_rule(key, active, *, require_postgres=False):
    settings = config(require_postgres=require_postgres)
    if settings is None:
        return learning.set_rule(key, active)
    if key not in learning.TEMPLATES:
        return False
    with connection(settings) as db:
        db.execute("SELECT pg_advisory_xact_lock(734952314)")
        if active and _state(db).get(key, {}).get("periods", 0) < 3:
            return False
        db.execute("INSERT INTO os_control.exclusion_rules (template,active) VALUES (%s,%s) "
                   "ON CONFLICT(template) DO UPDATE SET active=excluded.active", (key, bool(active)))
    return True
