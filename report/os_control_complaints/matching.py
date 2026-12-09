"""
Сопоставление жалоб из чатов с главной таблицей — действующие правила
(ред. 18.11.2026):

- ключи: номер заказа, телефон, дата, ресторан, суть (категория учебника);
- одного телефона/даты недостаточно для объединения разных жалоб;
- точное совпадение: номер заказа, либо совокупность телефон+ресторан+дата+
  категория (запись без номера заказа может считаться точной по совокупности);
- вероятное совпадение: частичные ключи (телефон+дата в пределах допуска,
  строка таблицы без даты и т.п.) — требует сверки и НЕ считается невнесённым;
- «запись не найдена» при неполных ключах — не доказанное невнесение;
- сверяется вся таблица, включая старые строки и строки без даты.
"""
from __future__ import annotations

import hashlib
import re
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from . import constants as c

COMPARISON_COLS = [
    "Ключ", "Источник", "Дата", "Сотрудник", "Тикеты", "Ресторан",
    "Категория жалобы", "Суть обращения", "Телефон Гостя", "Заказ",
    "Статус", "Результат сверки", "№ записи в главной", "Дата в главной",
    "Ресторан (по главной)", "Категория (по главной)", "Основание", "Расхождение ресторана", "Текст (по главной)", "Записи CSV", "Контекст (связь не подтверждена)",
]

_TYUMEN_REST_RE = re.compile(r"тюмен\w*\s*[№#]?\s*(\d+)", re.IGNORECASE)
_SPB_REST_RE = re.compile(
    r"(?:санкт-петербург\w*|петербург\w*|спб)\s*[№#]?\s*(\d+)", re.IGNORECASE
)
_NUM_REST_RE = re.compile(r"[№#]\s*(\d{1,2})(?!\d|-)")


def extract_restaurant(text: Any, orders: List[dict], source_label: str) -> Tuple[str, Optional[int], str]:
    """(город, номер ресторана, подпись) из заказа/текста/источника.
    Best-effort: если номер не найден — подпись пустая, это не критично."""
    city = ""
    rest: Optional[int] = None
    for o in orders or []:
        if o.get("city"):
            city = o["city"]
        if o.get("rest") is not None and rest is None:
            rest = o["rest"]
    s = str(text or "")
    m = _TYUMEN_REST_RE.search(s)
    if m:
        city, rest = "Тюмень", int(m.group(1))
    else:
        m = _SPB_REST_RE.search(s)
        if m:
            city, rest = "Санкт-Петербург", int(m.group(1))
        else:
            m = _NUM_REST_RE.search(s)
            if m:
                rest = int(m.group(1))
    if not city:
        city = "Тюмень" if "Тюмень" in source_label else "Санкт-Петербург"
    label = f"{city} №{rest}" if rest is not None else ""
    return city, rest, label


def build_main_index(main_df: pd.DataFrame) -> Dict[str, Dict[str, List[Dict[str, Any]]]]:
    """Индексы по телефону и по номеру заказа — по всей таблице, без
    фильтрации периодом (правило: сверять всю доступную таблицу)."""
    index: Dict[str, Dict[str, List[Dict[str, Any]]]] = {"by_phone": {}, "by_order": {}}
    if main_df is None or main_df.empty:
        return index
    for i, row in main_df.reset_index(drop=True).iterrows():
        record = row.to_dict()
        record["__row_num"] = record.get("Строка Excel", i + 2)
        phone = record.get("Телефон") or ""
        order = record.get("Заказ") or ""
        if phone:
            index["by_phone"].setdefault(phone, []).append(record)
        if order:
            index["by_order"].setdefault(str(order), []).append(record)
    return index


def restaurant_label(record: Dict[str, Any]) -> str:
    number = record.get("Номер ресторана")
    name = _text(record.get("Ресторан"))
    if number is not None and pd.notna(number):
        code = f"№{int(number)}"
        return code if not name or name == code else f"{code} — {name}"
    return name


def _date_diff(a: Optional[date], b: Optional[date]) -> Optional[int]:
    if a is None or b is None:
        return None
    return abs((a - b).days)


def _rest_ok(rest: Optional[int], cand: Dict[str, Any]) -> bool:
    cand_rest = cand.get("Номер ресторана")
    if rest is None or cand_rest is None or pd.isna(cand_rest):
        return True
    return int(cand_rest) == int(rest)


def _cat_ok(category: str, cand: Dict[str, Any]) -> bool:
    cand_cat = cand.get("Категория") or ""
    if not category or not cand_cat:
        return True
    return category == cand_cat


# Specific issue signals bridge differences in the journal's category names.
_ISSUE_PATTERNS = {
    "raw": r"сыр(?:ое|ая|ые|ой|ыми)|непропеч|не пропек",
    "dry": r"пересуш|сух(?:ая|ой|ие)|сухарь|засох",
    "burnt": r"подгор|пригор|сгорел",
    "cold": r"холодн|остыл",
    "crushed": r"мят(?:ая|ые|ом)|помял|перевернул",
    "delay": r"опозд|опазд|задерж|за ожидание|длительн.{0,10}ожидани",
    "onion": r"(?:не убрали|забыли убрать).{0,15}лук",
    "rude": r"нахам|хамств|нагруб",
}


def _text(value: Any) -> str:
    return "" if value is None or pd.isna(value) else str(value).strip()


def _issue_signals(text: str) -> set:
    return {key for key, pattern in _ISSUE_PATTERNS.items()
            if re.search(pattern, text.lower())}


def _same_issue(category: str, text: str, cand: Dict[str, Any]) -> bool:
    other = _text(cand.get("Текст"))
    signals, other_signals = _issue_signals(text), _issue_signals(other)
    if signals and other_signals and not signals.intersection(other_signals):
        return False
    if category and category == _text(cand.get("Категория")):
        return True
    # Broad category similarity alone must not confirm different complaints.
    return bool(signals.intersection(other_signals))


def match_complaint(
    phone: str,
    order_id: str,
    rest: Optional[int],
    cdate: Optional[date],
    category: str,
    index: Dict[str, Dict[str, List[Dict[str, Any]]]],
    tolerance_days: int = c.DEFAULT_TOLERANCE_DAYS,
    text: str = "",
) -> Tuple[str, Optional[Dict[str, Any]], str]:
    """Confirm a unique compatible record, expose restaurant contradictions."""
    order_candidates = index["by_order"].get(str(order_id), []) if order_id else []
    candidates = list(order_candidates)
    for cand in index["by_phone"].get(phone, []) if phone else []:
        if not any(cand is existing for existing in candidates):
            candidates.append(cand)
    ranked = []
    exact, conflicts = [], []
    for cand in candidates:
        same_order = bool(order_id and _text(cand.get("Заказ")) == str(order_id))
        order_conflict = bool(order_id and _text(cand.get("Заказ")) and not same_order)
        phone_conflict = bool(phone and _text(cand.get("Телефон")) and phone != _text(cand.get("Телефон")))
        diff = _date_diff(cdate, cand.get("Дата"))
        issue = _same_issue(category, text, cand)
        eligible = same_order or (diff is not None and diff <= tolerance_days) or (
            diff is None and _rest_ok(rest, cand) and issue)
        if not eligible:
            continue
        ranked.append((cand, same_order, diff, issue))
        # Same order is sufficient to expose a restaurant conflict even if the
        # category also differs. Phone-based conflicts require the same issue.
        if not _rest_ok(rest, cand) and not order_conflict and (
            same_order or (diff == 0 and issue)):
            conflicts.append(cand)
            continue
        strong_identity = (same_order and len(order_id) >= 6) or diff == 0
        if strong_identity and issue and _rest_ok(rest, cand) and not order_conflict and not phone_conflict:
            exact.append(cand)
    if conflicts:
        rows = "; ".join(f"строка {r.get('__row_num')}: №{int(r['Номер ресторана'])}" for r in conflicts)
        return c.STATUS_RESTAURANT_CONFLICT, conflicts[0], (
            f"В чате ресторан №{rest}; в таблице {rows}. Проверить ресторан и связь записей.")
    # Ambiguous matching rows must not disappear behind the first exact match.
    if len(exact) == 1:
        cand = exact[0]
        if len([r for r, _, _, issue in ranked if issue]) == 1:
            inferred = " (ресторан в чате не указан)" if rest is None else ""
            return c.STATUS_EXACT, cand, "единственная запись: заказ либо телефон + дата + суть" + inferred
    if ranked:
        ranked.sort(key=lambda item: (not item[1], not item[3], item[2] is None, item[2] or 0))
        rows = ", ".join(str(item[0].get("__row_num")) for item in ranked)
        return c.STATUS_PROBABLE, ranked[0][0], f"проверить неполные/противоречивые ключи; строки таблицы: {rows}"
    if not phone and not order_id:
        return c.STATUS_NO_KEYS, None, "нет телефона и номера заказа"
    return c.STATUS_NOT_ENTERED, None, "совпадений по ключам нет"


def result_label(status: str, basis: str) -> str:
    if status == c.STATUS_RESTAURANT_CONFLICT:
        return f"Расхождение ресторана: {basis}"
    if status == c.STATUS_EXACT:
        return f"{c.RESULT_EXACT}: {basis}"
    if status == c.STATUS_PROBABLE:
        return c.RESULT_PROBABLE
    if status == c.STATUS_NO_KEYS:
        return f"Требуется ручная сверка: {basis}"
    return c.RESULT_NOT_FOUND


def complaint_key(source: str, phone: str, order_id: str, cdate: Optional[date], text: str) -> str:
    """Устойчивый ключ жалобы для очереди ручной разметки."""
    digest = hashlib.sha1(str(text or "").encode("utf-8")).hexdigest()[:10]
    day = cdate.isoformat() if cdate else ""
    return f"{source}|{order_id or phone}|{day}|{digest}"


def format_guest_phone(phone: str) -> str:
    """Столбец «Телефон Гостя»: номер из сообщения Битрикс либо явная
    пометка об отсутствии (правило 17.11.2026)."""
    if not phone:
        return c.NO_PHONE_LABEL
    return f"+{phone}"