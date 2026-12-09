"""Conservative use of restaurant chat exports in the KPI pilot."""
import io
import re
from collections import defaultdict
from datetime import timedelta
from typing import NamedTuple

import pandas as pd

from report.os_control_complaints.phone import find_orders_in_text, find_phones_in_text
from report.os_control_complaints.data import load_chat_messages
from report.os_work.constants import OS_BITRIX_AUTHORS

LABELS = {"Санкт-Петербург": "Обратная связь Гости", "Тюмень": "Гости ОС Тюмень"}
RESTAURANT = re.compile(r"(?:^\s*(?:ресторан\s*)?[№#]\s*|\bресторан\s*№?\s*)(\d{1,2})(?!\d)")
TICKET = re.compile(r"\b(?:тикет(?:а|у)?|обращение)\s*[№#:]?\s*(\d{6,9})(?!\d)")
BONUS_ACTION = re.compile(
    r"\b(?:предложили|начислили|выдали|отправили|вручили|подарили|выдали|выслали)"
    r"\b[^.!?]{0,80}\b(?:бонус\w*|балл\w*|купон\w*|промо[- ]?код\w*)"
    r"|\b(?:бонус\w*|балл\w*|купон\w*|промо[- ]?код\w*)\b[^.!?]{0,35}"
    r"\b(?:предложен\w*|начислен\w*|выдан\w*|отправлен\w*|выслан\w*)"
)
OTHER_ACTION = re.compile(
    r"\b(?:вернули|возвратили)\b[^.!?]{0,40}\b(?:деньги|оплату|средства)"
    r"|\b(?:довезли|заменили|переделали|привезли новую|перепекли)\b"
)
TO_GUEST = re.compile(r"\b(?:гостю|гостю на|клиенту|с гостем|клиент[а-я]* получил)\b")
NO_ACTION = re.compile(r"\b(?:если|не|необходимо|нужно|попросили|прошу|планируем|обещали)\b")


class ChatRow(NamedTuple):
    time: object
    ref: str
    operator: bool
    author: str
    text: str
    phones: frozenset
    orders: frozenset
    tickets: frozenset
    rests: frozenset


class Evidence(NamedTuple):
    transfer: ChatRow
    outcome: str = ""
    reply: ChatRow = None


def order_keys(text, city):
    return frozenset((o["rest"], o["order_id"]) for o in find_orders_in_text(text)
                     if o["rest"] is not None and (not o["city"] or o["city"] == city))


def read_bitrix(files):
    """Reuse the local CSV reader; a bad optional input must not stop CRM reporting."""
    warnings = []
    supplied = {city for city, raw in files.items() if raw is not None}
    frames = [load_chat_messages(io.BytesIO(files[city]), LABELS[city], warnings) for city in LABELS if city in supplied]
    nonempty = [frame for frame in frames if not frame.empty]
    frame = pd.concat(nonempty, ignore_index=True).sort_values("Дата", kind="stable") if nonempty else pd.DataFrame()
    if not frame.empty:
        frame["Сотрудник ОС"] = frame["Автор"].map(lambda author: OS_BITRIX_AUTHORS.get(str(author).strip(), ""))
    locations = {label: city for city, label in LABELS.items()}
    messages = defaultdict(list)
    for _, row in frame.iterrows():
        if pd.isna(row["Дата"]):
            continue
        city = locations.get(row["Источник"])
        if city not in supplied:
            continue
        text = str(row["Текст"])
        orders = order_keys(text, city)
        rests = {int(n) for n in RESTAURANT.findall(text)} | {o[0] for o in orders}
        messages[city].append(ChatRow(
            row["Дата"].to_pydatetime(), str(row["Записи CSV"]), bool(row["Сотрудник ОС"]),
            str(row["Автор"]).strip(), text, frozenset(find_phones_in_text(text)),
            orders, frozenset(map(int, TICKET.findall(text))), frozenset(rests),
        ))
    for city in supplied:
        if not messages.get(city) and not any(LABELS[city] in message for message in warnings):
            warnings.append(f"{city}: в CSV не нашлось сообщений с датами.")
    return messages, supplied, warnings


def explicit_outcome(text, normalize, *, completed_only=False):
    # A transfer, an acknowledgement, or a request to issue compensation is not an outcome.
    for sentence in re.split(r"(?<=[.!?])\s+|[\r\n]+", text):
        t = normalize(sentence)
        if not t or NO_ACTION.search(t):
            continue
        bonus_matches = BONUS_ACTION.finditer(t)
        if TO_GUEST.search(t) and any(
                not completed_only or not re.search(r"\bпредлож\w*", found[0]) for found in bonus_matches):
            return "компенсация гостю подтверждена"
        if TO_GUEST.search(t) and OTHER_ACTION.search(t):
            return "действие для гостя подтверждено"
    return ""


def find_evidence(rows, *, number, created, rest, phone, guest, journal_context, city, topics, terms, normalize, cutoff):
    if rest is None or not rows:
        return None
    guest_topic, guest_terms = topics(guest), terms(guest)
    journal_topic = topics(journal_context)
    original_orders = {v for v in order_keys(guest, city) if v[0] == rest}
    upper = min(cutoff, created + timedelta(days=2))
    transfers = []
    for row in rows:
        if not row.operator or not created - timedelta(minutes=5) <= row.time <= upper or row.rests != {rest}:
            continue
        precise = number in row.tickets or bool(original_orders & row.orders)
        via_phone = bool(phone and row.phones == {phone})
        if not (precise or via_phone):
            continue
        row_topics = topics(row.text)
        core = (row_topics & guest_topic) - {"Опоздание"}
        matching_terms = len(terms(row.text) & guest_terms) >= 2
        journal_matches = not (guest_topic - {"Опоздание"}) and len(row_topics & journal_topic - {"Опоздание"}) == 1
        if precise or core or matching_terms or journal_matches:
            transfers.append(row)
    if len(transfers) != 1:
        return None
    transfer = transfers[0]
    evidence = []
    for row in rows:
        if row.operator or not row.author or not transfer.time < row.time <= upper:
            continue
        if row.rests and row.rests != {rest} or row.phones and phone and row.phones != {phone}:
            continue
        linked = number in row.tickets or (len(transfer.orders) == 1 and row.orders == transfer.orders)
        # Shared phone alone cannot link a reply. Need the restaurant and the complaint as well.
        same_phone_topic = (phone and row.phones == {phone} and row.rests == {rest}
                            and bool((topics(transfer.text) & topics(row.text)) - {"Опоздание"})
                            and len(terms(transfer.text) & terms(row.text)) >= 2)
        if not (linked or same_phone_topic):
            continue
        outcome = explicit_outcome(row.text, normalize)
        if outcome:
            evidence.append(Evidence(transfer, outcome, row))
    bonus = [e for e in evidence if e.outcome == "компенсация гостю подтверждена"]
    if bonus:
        return bonus[0]
    return evidence[0] if evidence else Evidence(transfer)
