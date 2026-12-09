"""Independent, deterministic KPI pilot. No uploads to third-party APIs."""
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from html import unescape
import io
import json
import re
from statistics import mean

from openpyxl import load_workbook
from report.os_control_complaints.phone import find_phones_in_text, normalize_phone
from report.os_work import constants as c
from report.os_work.crm import _parse_ts, parse_crm_export
from report.os_work.restaurants import load_reference
from report.os_work.speed import is_closing, work_minutes
from report.os_kpi_bitrix import find_evidence, read_bitrix
from report.os_kpi_special import cold_signal, late_coupon, service_signals, service_state

SPB, TMN = "Санкт-Петербург", "Тюмень"
CITIES = (SPB, TMN)
SOURCE_REVIEW = "Не хватает данных источника"
CHANNEL_SKIPPED = "other_channels"
FORM_SOURCE = "site"
NO_WAIT = "no_wait"
INCOMPLETE = "incomplete"
FIRST_TARGET = 10
DELAY_MIN = 10
FIRST_FLAG = "Первый ответ ≤10 мин"
SOLVED, UNSOLVED = "Решено", "Не решено"
REVIEW, ENTRY = "Требует проверки", "Требует проверки внесения"
NOT_COMPLAINT = "Не жалоба"
DELIVERY_DELAY = "Опоздание / задержка"
DELIVERY_MISSING = "Сообщили о недоставке"
NO_COMPLAINT_SIGNAL = "Жалоба не подтверждена"
NOT_EVALUATED = {NOT_COMPLAINT, DELIVERY_DELAY, DELIVERY_MISSING, NO_COMPLAINT_SIGNAL}
FAREWELL_OK, FAREWELL_MISSING, FAREWELL_SKIP = "Есть прощание", "Нет прощания", "Не оценивается"

# Ручная разметка Кати для конкретных тикетов. На скорость, прощание
# и отдельный список упоминаний недоставки не влияет.
def _configured_non_complaints():
    # Ticket IDs are configuration, never part of the public repository.
    import os
    value = os.environ.get("OS_CONTROL_KNOWN_NOT_COMPLAINT")
    if value is not None:
        return frozenset(int(n) for n in value.split(",") if n.isdecimal())
    import streamlit as st
    try:
        values = st.secrets["os_control_rules"]["confirmed_not_complaint"]
    except (FileNotFoundError, KeyError):
        return frozenset()
    return frozenset(n for n in values if type(n) is int and n > 0)


CONFIRMED_NOT_COMPLAINT = _configured_non_complaints()


def norm(value):
    text = unescape(re.sub(r"<[^>]*>", " ", str(value or "")))
    return re.sub(r"\s+", " ", text.lower().replace("ё", "е")).strip()


SYSTEM_NOTICE = re.compile(
    r"^(?:системное сообщение|чат (?:закрыт|завершен)|диалог (?:закрыт|завершен)|"
    r"оператор (?:подключ|заверш)|переводим на оператора|гость покинул чат)"
)


def guest_turn(message):
    # For LIA the CRM records plain guest replies after handoff from the
    # bot under «Системный пользователь». Technical entries stay excluded.
    return message.kind == "guest" or (
        message.kind == "system" and (bool(message.attachments) or
        (bool(norm(message.text)) and not SYSTEM_NOTICE.search(norm(message.text))))
    )


def kpi_waits(messages, as_of):
    """One wait per run of guest messages, from its first message."""
    waits, start, previous = [], None, ""
    for msg in sorted(messages, key=lambda x: x.ts):
        # A new handoff can include older bot transcripts from other sessions.
        # Only messages in this ticket's active conversation start the clock.
        if msg.pre_history or msg.ts > as_of:
            continue
        if guest_turn(msg):
            if start is None and (msg.attachments or not is_closing(msg.text, previous)):
                start = msg.ts
        elif msg.kind == "staff":
            previous = msg.text
            if start is not None:
                waits.append((start, msg.ts, msg.author, work_minutes(start, msg.ts)))
                start = None
    if start is not None:
        waits.append((start, None, "", work_minutes(start, as_of)))
    return waits


def summarize_speed(rows):
    eligible = [r for r in rows if r[FIRST_FLAG] is not None]
    first = [r["Первый ответ, мин"] for r in rows if r["Первый ответ, мин"] is not None]
    repeats = sum(r["Последующих ответов"] or 0 for r in rows)
    minutes = sum(r.get("_repeat_minutes") or 0 for r in rows)
    waiting = [r for r in rows if r.get("Открытое ожидание, мин") is not None]
    answered = len(first) + repeats
    return dict(eligible=len(eligible), on_time=sum(r[FIRST_FLAG] for r in eligible),
                first_mean=mean(first) if first else None, repeat_count=repeats,
                repeat_minutes=round(minutes, 2), repeat_mean=minutes / repeats if repeats else None,
                all_mean=(sum(first) + minutes) / answered if answered else None,
                unanswered=len(waiting),
                unanswered_first=sum(r["Первый ответ, мин"] is None for r in waiting))


ASSET = r"\b(?:бонус\w*|балл\w*|купон\w*|промо[\s-]?код\w*)\b"
OFFER = re.compile(
    r"\b(?:готов\w*|хот(?:им|ели бы)|можем|давайте|предлагаем|в качестве (?:компенсации|извинения))"
    r"\b[^.!?]{0,80}\b(?:предлож\w*|начисл\w*|вышл\w*|предостав\w*|подар\w*|вернуть|возместить)"
    r"\b[^.!?]{0,120}" + ASSET
)
ISSUED = re.compile(
    r"\b(?:дарим|выдали|начислили|отправили|высылаем)\b[^.!?]{0,45}"
    r"(?:вам\b[^.!?]{0,55}" + ASSET + r"|" + ASSET + r"[^.!?]{0,24}\bвам\b)"
    r"|\bваш (?:купон|промокод)\s*(?:\s+на [\w ]{1,35})?\s*[-–—:]\s*"
    r"(?=[a-z0-9]{5,}\b)(?=[a-z0-9]*\d)[a-z0-9]+\b"
    r"|\b(?:бонус\w*|балл\w*)\s+(?:вам\s+)?начислен\w*\b"
)
NEG = re.compile(r"\b(?:не (?:можем|готовы|сможем|начислили|выдали)|не предусмотрен\w*|не положен\w*)\b")
SIGNAL = re.compile(r"как (?:вы )?на это смотрите|как (?:вы )?смотрите на это|\bкомпенсац\w*")


DELAY_TEMPLATE = re.compile(
    r"(?=.*(?:позднее|более чем за|дольше)\s+45\s*мин)(?=.*25\s*%)"
    r"(?=.*(?:позднее|более чем за|дольше)\s+60\s*мин)(?=.*50\s*%)"
)
# Canonical wording uses «позднее чем 45 минут»; normalize the filler word.
def is_delay_template(text):
    return bool(DELAY_TEMPLATE.search(re.sub(r"\bпозднее чем\b", "позднее", norm(text))))


def compensation(messages):
    uncertain = False
    for msg in messages:
        if msg.pre_history or msg.kind != "staff" or msg.author not in c.OS_CRM_ACCOUNTS:
            continue
        # Общие условия выдачи бонусов за опоздание не являются предложением
        # компенсации именно по этому обращению. Оставляем возможный текст до
        # условий, если сотрудник дополнительно предложил другое решение.
        text = norm(msg.text)
        if is_delay_template(text):
            start = re.search(r"в случае|если [^.!?]{0,70}(?:позднее|дольше|более чем за)", text)
            text = text[:start.start()] if start else ""
        if (ISSUED.search(text) or OFFER.search(text)) and not NEG.search(text):
            return True
        if SIGNAL.search(text) or re.search(ASSET, text):
            uncertain = True
    return None if uncertain else False


TOPICS = {
    "Комплектация": r"не (?:долож|полож|привез|отда|переда|достав)|недовез|недолож|не хватает|не весь заказ|не тот заказ|(?:выдал\w*|привез\w*)\s+не (?:мой|наш) заказ|не та пицца|перепута|вместо|комплект",
    "Приготовление": r"подгор|сгоре|сыр(?:ая|ые|ой|ое) (?:пицц|тест|борт)|не пропек|пересол|ингредиент|(?:заказывал\w*|заказал\w*)[^.!?]{0,40}борт\w*[^.!?]{0,30}\bа\b[^.!?]{0,26}(?:сделал\w*|приготовил\w*)|ошибка в приготовлении|без (?:перца|халапеньо|халапенью|грибов|анчоусов|томат(?:ов|а))\b|(?:перца|халапеньо|халапенью|грибов|анчоусов) в пицце нет",
    "Качество": r"пересуш|засох|испорчен|посторонн|продукт|волос|перевернул|развал|испачкал|помял\w*|мят\w*\s+пицц\w*|пицц\w*[^.!?]{0,26}\bмят\w*",
    "Опоздание": r"опозда|опаздыва|задерж|не доставили вовремя|позже обещан",
    "Сервис": r"нагруб|хамств|нахами|жалоб[ауы] на сервис",
}
STOP = set("заказ пицца клиент добрый вечер утром поздно здравствуйте проблема вчера сегодня именное есть очень спасибо привезли".split())


def topics(text):
    cleaned = re.sub(r"\b(?:вовремя|в срок)\s+не достав(?:или|лен\w*)\b", " ", norm(text))
    return {k for k, pattern in TOPICS.items() if re.search(pattern, cleaned)}


NOT_DELIVERED = re.compile(
    r"(?<!весь )\b(?:заказ(?:а|ом)?(?:\s*(?:№|#)?\s*\d+(?:-\d+)*)?(?:\s+(?:так и|все еще|еще|до сих пор|мне|нам)){0,3}"
    r"\s+не\s+(?:доставлен\w*|доставили|привезли)"
    r"|не\s+(?:доставили|привезли)\s+(?:(?:мой|наш|сам|самого|вам|нам|мне)\s+)*заказ)\b"
    r"(?!\s+(?:вовремя|в\s+срок|полностью|целиком))"
)
THANKS_CLOSING = re.compile(
    r"\b(?:спасибо|благодарим)(?:\s+(?:большое|вас|вам)){0,2}\s+за\s+(?:ваше\s+)?(?:обращение|обратную связь)"
    r"[\s.!…):😊🙂🙏]*$"
)
GOODBYE = re.compile(
    r"\b(?:(?:хорошего|приятного|чудесного|отличного|доброго|прекрасного)(?:\s+(?:вам|вас|и|приятного|хорошего)){0,2}\s+(?:дня|вечера|утра|ночи|времени суток|отдыха|выходного|выходных)"
    r"|всего\s+(?:вам\s+)?(?:доброго|хорошего|наилучшего)|до\s+(?:свидания|новых встреч))\b"
)


def active_messages(card, cutoff=None):
    return [m for m in card.messages if not m.pre_history and (cutoff is None or m.ts <= cutoff)]


def mentions_nondelivery(text):
    # Не считаем вопрос о статусе, предположение или опоздание.
    for sentence in re.split(r"(?<=[.!?])\s+|[\r\n]+", str(text or "")):
        sentence = norm(sentence)
        if not sentence.endswith("?") and not re.search(r"\b(?:если|может быть)\b", sentence) and NOT_DELIVERED.search(sentence):
            return True
    return False


def restaurant_number(card, restaurants):
    rid = str(card.restaurant_id or "")
    return restaurants.get(int(rid), {}).get("number") if rid.isdigit() else None


def farewell(card, messages, complete):
    if not complete:
        return FAREWELL_SKIP, None, "История неполная"
    if card.status.lower() not in {"closed", "completed"}:
        return FAREWELL_SKIP, None, "Тикет ещё не закрыт"
    staff = [m for m in messages if m.kind == "staff" and m.author in c.OS_CRM_ACCOUNTS]
    if not staff:
        return FAREWELL_SKIP, None, "Нет ответа сотрудника ОС"
    last = max(enumerate(staff), key=lambda x: (x[1].ts, x[0]))[1]
    text = norm(last.text)
    ok = GOODBYE.search(text) or THANKS_CLOSING.search(text)
    return (FAREWELL_OK if ok else FAREWELL_MISSING), last, (
        "В последнем ответе сотрудника есть прощание" if ok
        else "В последнем ответе сотрудника не найдено прощание"
    )


def terms(text):
    return {w[:5] for w in re.findall(r"[а-я]{5,}", norm(text)) if w not in STOP}


def _day(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(str(value).strip(), fmt).date()
        except ValueError:
            pass
    return None


def read_journal(raw, city=SPB):
    """Only records from the SPb worksheet; malformed inputs cannot imply absence."""
    if raw is None:
        return None, set()
    book = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    records, gaps = defaultdict(list), set()
    try:
        sheet_name = "Обращения" if city == SPB else "Лист1"
        if sheet_name not in book.sheetnames:
            raise ValueError(f"В Excel для города {city} нужен лист «{sheet_name}».")
        sheet = book[sheet_name]
        source = iter(sheet.values)
        required = ("ресторан", "жалоба", "комментарий", "решение")
        columns = None
        for line in range(1, 11):
            row = next(source, ())
            header = {norm(x): i for i, x in enumerate(row) if x}
            if all(x in header for x in required):
                columns = header
                break
        if columns is None:
            raise ValueError(f"В журнале ({city}) не найдены «Ресторан», «Жалоба», «Комментарий» и «Решение».")
        phone_headers = ("номер телефона", "телефон гостя", "номер телефона гостя",
                         "номер телефона клиента", "телефон клиента", "телефон")
        phone_col = next((name for name in phone_headers if name in columns), None)
        if phone_col is None:
            if city == TMN:
                return None, set()
            raise ValueError(f"В журнале ({city}) не найдена колонка «Номер телефона».")
        for i, row in enumerate(source, line + 1):
            def cell(name):
                index = columns[name]
                return row[index] if index < len(row) else None
            if not norm(cell("жалоба")) or norm(cell("жалоба")) == "жалоба":
                continue
            phone = normalize_phone(cell(phone_col))
            day = _day(row[columns.get("дата", 0)])
            rest = re.fullmatch(r"(?:(?:тюмень\s*)?№\s*)?(\d+)(?:\.0)?(?:\s*[-–—].*)?", norm(cell("ресторан")))
            if not phone or not day:
                gaps.add((day, int(rest[1]) if rest else None))
                continue
            val = norm(cell("решение"))
            records[phone].append((i, day, int(rest[1]) if rest else None,
                                   norm(cell("жалоба")), norm(cell("комментарий")),
                                   val not in {"", "-", "—", "нет", "в работе", "уточняется"}))
    finally:
        book.close()
    return records, gaps


def complaint_context(card):
    return " ".join(m.text for m in active_messages(card) if guest_turn(m))


def form_context(card):
    # The site form is a submission, not a chat: do not classify staff replies
    # or technical messages as complaints by the guest.
    return card.description or " ".join(
        m.text for m in active_messages(card) if guest_turn(m)
    )


def complaint_phone(card):
    phone = normalize_phone(card.phone)
    if phone or card.source != FORM_SOURCE:
        return phone
    phones = find_phones_in_text(form_context(card))
    return phones[0] if len(phones) == 1 else ""


def assess_form(card, journal, restaurants, gaps=(), missing_journal_reason=None, evidence=None):
    """For forms, only the matching OS journal entry decides the outcome."""
    text = form_context(card)
    missing = mentions_nondelivery(text)
    cleaned = NOT_DELIVERED.sub(" ", norm(text)) if missing else norm(text)
    category = topics(cleaned) - {"Опоздание"}
    delay = "Опоздание" in topics(text)
    if card.number in CONFIRMED_NOT_COMPLAINT:
        return NOT_COMPLAINT, "Катя отметила тикет как не жалобу", "", None
    if not category and (cold_signal(text) or service_signals(text)):
        return NOT_COMPLAINT, "Отдельный операционный случай", "", None
    if evidence:
        category |= topics(evidence.transfer.text) - {"Опоздание"}
    phone = complaint_phone(card)
    rest = restaurant_number(card, restaurants)
    nearby = [r for r in (journal or {}).get(phone, ())
              if abs((r[1] - card.created.date()).days) <= 1]
    same_rest = [r for r in nearby if r[2] == rest and rest is not None
                 and not r[3].startswith(("опоздан", "задержк", "недоставк"))]
    body_terms = terms(cleaned)
    matched = [r for r in same_rest if (
        topics(" ".join(r[3:5])) & category or
        len(terms(r[4]) & body_terms) >= 2
    )]
    if not category and not matched:
        if missing:
            return DELIVERY_MISSING, "В форме сообщили о недоставке; учитывается отдельно", "", None
        if delay:
            return DELIVERY_DELAY, "Основная тема формы — время доставки", "", None
        return NO_COMPLAINT_SIGNAL, "В форме нет подтверждённых признаков жалобы", "", None
    if journal is None:
        return SOURCE_REVIEW, missing_journal_reason or "Не загружен журнал города", "", None
    if not phone or rest is None:
        return SOURCE_REVIEW, "В форме не найден телефон гостя или номер ресторана", "", None
    if len(matched) > 1:
        return REVIEW, "Форма: несколько подходящих записей в журнале ОС", "", None
    if matched:
        row = matched[0]
        if row[5]:
            return SOLVED, "Форма: в журнале ОС заполнено поле «Решение»", "", row[0]
        return UNSOLVED, "Форма: в журнале ОС пустое поле «Решение»", "", row[0]
    if same_rest:
        return REVIEW, "Форма: телефон, дата и ресторан совпали, но тема не подтверждена", "", (
            same_rest[0][0] if len(same_rest) == 1 else None
        )
    if any(r[2] != rest for r in nearby):
        return REVIEW, "Форма: по телефону найдена запись с другим рестораном", "", None
    if any((day is None or abs((day - card.created.date()).days) <= 1)
           and (number is None or number == rest) for day, number in gaps):
        return SOURCE_REVIEW, "Форма: в журнале есть неполные записи, решение нельзя сверить", "", None
    return UNSOLVED, "Форма: в журнале ОС нет записи и решения", "", None


def assess(card, journal, covered, complete, restaurants, gaps=(), missing_journal_reason=None, evidence=None):
    messages = active_messages(card)
    guest_messages = [m for m in messages if guest_turn(m)]
    guest = " ".join(m.text for m in guest_messages)
    missing = any(mentions_nondelivery(m.text) for m in guest_messages)
    # Отдельная реплика «заказ не доставлен» не означает недостающую позицию.
    cleaned = " ".join(NOT_DELIVERED.sub(" ", norm(m.text)) if mentions_nondelivery(m.text)
                       else norm(m.text) for m in guest_messages)
    cleaned = re.sub(r"\bне достав(?:или|лен\w*) (?:вовремя|в срок)\b", " ", cleaned)
    category = topics(cleaned)
    other = category - {"Опоздание"}
    delay = ("Опоздание" in topics(guest) or bool(re.search(r"\bне достав(?:или|лен\w*) в срок\b", norm(guest)))) or any(
        m.kind == "staff" and m.author in c.OS_CRM_ACCOUNTS and is_delay_template(m.text)
        for m in messages
    )
    if card.number in CONFIRMED_NOT_COMPLAINT:
        return NOT_COMPLAINT, "Катя отметила тикет как не жалобу", "", None
    if missing and not other:
        return DELIVERY_MISSING, "В переписке есть сообщение о недоставке; учитывается отдельно", "", None
    if delay and not other:
        return DELIVERY_DELAY, "Основная тема — время доставки; не входит в решённость", "", None
    if not other and (cold_signal(guest) or service_signals(guest)):
        return NOT_COMPLAINT, "Отдельный операционный случай", "", None
    award = compensation(messages)
    if evidence and evidence.outcome == "компенсация гостю подтверждена":
        award = True
    # Bitrix can clarify a complaint where CRM contains only a photo or very short replies.
    chat_context = evidence.transfer.text if evidence else ""
    if not category and evidence:
        category = topics(chat_context) - {"Опоздание"}
    phone = normalize_phone(card.phone)
    rest = restaurant_number(card, restaurants)
    nearby = [r for r in (journal or {}).get(phone, ())
              if abs((r[1] - card.created.date()).days) <= 1]
    if not category and award is False and not nearby:
        return NO_COMPLAINT_SIGNAL, "В переписке нет явных признаков жалобы с возможной компенсацией", "", None
    # Missing inputs are not a case for the operator to resolve manually.
    if journal is None:
        return SOURCE_REVIEW, missing_journal_reason or "Не загружен журнал города", "", None
    if not complete:
        return SOURCE_REVIEW, "История CRM неполная", "", None
    if not phone or rest is None:
        return SOURCE_REVIEW, "В CRM нет телефона гостя или номера ресторана", "", None
    if (delay or missing) and other:
        return REVIEW, "Помимо доставки есть другая тема: " + ", ".join(sorted(other)), "", None
    same_rest = [r for r in nearby if r[2] == rest]
    if len(same_rest) > 1 or len(category) > 1:
        return REVIEW, "Несколько записей или тем; не переносим решение между жалобами", "", None
    row = None
    if same_rest:
        r = same_rest[0]
        same_topic = topics(r[3] + " " + r[4]) & category
        same_context = terms(r[4]) & terms(guest)
        if evidence and not same_context:
            same_context = len(terms(r[4]) & terms(chat_context)) >= 2
        if not (same_topic or same_context):
            return REVIEW, "Телефон, дата и ресторан совпали, но не подтверждена суть", "", r[0]
        row = r
    elif nearby:
        return REVIEW, "По телефону найдена запись с другим рестораном", "", nearby[0][0]
    elif not covered or any((day is None or abs((day - card.created.date()).days) <= 1)
                            and (number is None or number == rest) for day, number in gaps):
        return SOURCE_REVIEW, "Не подтверждено, что журнал полный за этот день", "", None
    if not category and row is None:
        return REVIEW, "Не подтверждено, что это жалоба с возможной компенсацией", "", None
    if award is None:
        return REVIEW, "Неоднозначная реплика о компенсации", "", row[0] if row else None
    filled = bool(row and row[5])
    if award and filled:
        reason = "Компенсация подтверждена; решение записано"
        if evidence and evidence.outcome == "компенсация гостю подтверждена":
            reason = "В Битриксе подтверждена компенсация гостю; в журнале есть решение"
        return SOLVED, reason, "Да", row[0]
    if award:
        return ENTRY, "Поле «Решение» пустое" if row else "Строка не найдена", "Да", row[0] if row else None
    if filled:
        return REVIEW, "Решение записано, предложение/выдача не найдены", "Нет", row[0]
    last = norm(" ".join(m.text for m in messages[-6:] if m.kind in ("guest", "staff")))
    if "решили" in last or re.search(r"\b(?:нарушени\w* не (?:выявл|нашл)|все проверили|ошибки нет|привезли взамен|вернули деньги)\b", last):
        return REVIEW, "В переписке есть возможное решение без компенсации", "Нет", row[0] if row else None
    if evidence:
        reason = ("В Битриксе есть итог без подтверждения компенсации" if evidence.outcome
                  else "Передача в ресторан подтверждена, итог по жалобе не подтверждён")
        return REVIEW, reason, "Нет", row[0] if row else None
    return UNSOLVED, "Ни решения в журнале, ни предложения в CRM не найдено", "Нет", row[0] if row else None


def _stamp(value):
    return value.isoformat(sep=" ", timespec="seconds") if value is not None else None


def _excluded_speed(card, reason):
    return {"Тикет": card.number, "Дата": card.created.date().isoformat(),
            "Город": card.city, "Учет скорости": reason, "Первое сообщение, МСК": None,
            "Первый ответ, МСК": None, "Первый ответил": None,
            "Первый ответ, мин": None, FIRST_FLAG: None, "Последующих ответов": None,
            "Среднее время повторного ответа, мин": None,
            "_repeat_minutes": None, "Открытое ожидание, мин": None}


def build_pilot(crm_bytes, journal_bytes, start, end, journal_covers_period=False,
                *, tmn_journal_bytes=None, tmn_covers_period=False, city=None, bitrix_spb=None, bitrix_tmn=None, details=None):
    if start > end:
        raise ValueError("Начало периода не может быть позже конца.")
    payload = json.loads(crm_bytes.decode("utf-8-sig"))
    # Forms sometimes exist only in the registry. Their submission is still
    # usable even when there is no separate export of a dialogue.
    dialogs = list(payload.get("dialogs") or ())
    dialog_numbers = {int(d["number"]) for d in dialogs if d.get("number")}
    for item in (payload.get("registry") or {}).get("items") or ():
        if item.get("source") == FORM_SOURCE and item.get("number"):
            number = int(item["number"])
            if number not in dialog_numbers:
                dialogs.append({"number": number})
                dialog_numbers.add(number)
    payload["dialogs"] = dialogs
    export = parse_crm_export(payload)
    if not export.period_from or not export.period_to or start < export.period_from or end > export.period_to:
        raise ValueError("Выбранные даты должны входить в период выгрузки CRM.")
    cutoff = _parse_ts(payload.get("finished_at") or payload.get("collected_at"))
    if cutoff is None:
        raise ValueError("В выгрузке отсутствует дата её формирования.")
    complete_cards = {int(d["number"]) for d in payload.get("dialogs", ())
                      if d.get("number") and d.get("complete")}
    selected = (city,) if city in CITIES else CITIES
    sources = {}
    for location, raw, confirmed in (
        (SPB, journal_bytes, journal_covers_period), (TMN, tmn_journal_bytes, tmn_covers_period)
    ):
        if location not in selected:
            continue
        journal, gaps = read_journal(raw, location)
        # Пользователь подтверждает полноту выгрузки, а не наличие жалоб
        # в первый и последний день; журнал не обязан содержать запись на каждый день.
        covered = journal is not None and confirmed
        missing = ("Журнал загружен, но в нём нет колонки с телефоном гостя" if raw is not None
                   else "Не загружен журнал города") if journal is None else None
        sources[location] = (journal, covered, gaps, missing)
    speed, resolution, delays, farewells = [], [], [], Counter()
    unanswered, all_waits, late, load_messages = [], [], [], []
    participants, card_notes = {}, {}
    nondelivery = defaultdict(set)
    limitations, by_operator = Counter(), defaultdict(Counter)
    restaurants = load_reference()
    bitrix_files = {location: raw for location, raw in ((SPB, bitrix_spb), (TMN, bitrix_tmn)) if location in selected}
    bitrix, bitrix_supplied, bitrix_warnings = read_bitrix(bitrix_files)
    cards = [card for card in export.cards if card.city in selected and card.created
             and start <= card.created.date() <= end]
    bitrix_matches, assigned_to = {}, Counter()
    for card in cards:
        if card.source not in ("lia", FORM_SOURCE) or not bitrix.get(card.city):
            continue
        rest = restaurant_number(card, restaurants)
        phone = complaint_phone(card)
        journal = sources[card.city][0]
        rows = [r for r in (journal or {}).get(phone, ())
                if r[1] == card.created.date() and r[2] == rest]
        context = " ".join(rows[0][3:5]) if len(rows) == 1 else ""
        evidence = find_evidence(
            bitrix[card.city], number=card.number, created=card.created, rest=rest, phone=phone,
            guest=form_context(card) if card.source == FORM_SOURCE else complaint_context(card),
            journal_context=context, city=card.city,
            topics=topics, terms=terms, normalize=norm, cutoff=cutoff,
        )
        if evidence:
            bitrix_matches[card.number] = evidence
            assigned_to[(card.city, evidence.transfer.ref)] += 1
    from report.os_kpi_learning import inquiry_template
    bitrix_ticket_refs = {(city, ticket) for city, items in bitrix.items()
                          for item in items for ticket in item.tickets}
    cold_rows, service_rows, coupon_rows = [], [], []
    for card in cards:
        msg_active = sorted(active_messages(card, cutoff), key=lambda m: m.ts)
        named = set(c.OS_CRM_ACCOUNTS[m.author] for m in msg_active
                    if m.kind == "staff" and m.author in c.OS_CRM_ACCOUNTS)
        assigned_name = c.OS_CRM_ACCOUNTS.get(card.assignee) or c.OS_BITRIX_AUTHORS.get(card.assignee, "")
        if assigned_name:
            named.add(assigned_name)
        participants[card.city, card.number] = named
        if details is not None:
            load_messages += [(card.city, card.number, m.ts, "Гость" if guest_turn(m) else c.OS_CRM_ACCOUNTS[m.author])
                              for m in msg_active if card.source == "lia" and start <= m.ts.date() <= end and
                              (guest_turn(m) or m.kind == "staff" and m.author in c.OS_CRM_ACCOUNTS)]
            if card.source == FORM_SOURCE:
                load_messages.append((card.city, card.number, card.created, "Форма"))
            guest_text = form_context(card) if card.source == FORM_SOURCE else complaint_context(card)
            card_notes[card.city, card.number] = {
                "Сотрудники": ", ".join(sorted(named)), "Ресторан №": restaurant_number(card, restaurants),
                "Канал": "Форма обратной связи" if card.source == FORM_SOURCE else "Чат" if card.source == "lia" else "Другой",
                "Эскалация": any(x in guest_text.lower() for x in c.THREAT_KEYWORDS),
                "Брань": any(x in guest_text.lower() for x in c.ABUSE_MARKERS),
            }
        is_form = card.source == FORM_SOURCE
        if details is not None or card.source == "lia":
            guest = [(i, m.text) for i, m in enumerate(msg_active) if guest_turn(m)]
            # Forms have no CRM response thread. The description is the guest's submission.
            if is_form:
                guest = [(-1, form_context(card))]
            elif not guest and card.source != "lia" and card.description and "Бот (" not in card.description:
                guest = [(-1, card.description)]
            body = " ".join(t for _, t in guest)
            staff = [(i, m.text) for i, m in enumerate(msg_active)
                     if m.kind == "staff" and m.author in c.OS_CRM_ACCOUNTS]
            owner = assigned_name or (next(iter(named)) if len(named) == 1 else "")
            phone = complaint_phone(card)
            info = {"Ресторан №": restaurant_number(card, restaurants), "Телефон гостя": "+" + phone if phone else "",
                    "Тикет": card.number, "Дата": card.created.date().isoformat(), "Город": card.city,
                    "Канал": "Форма обратной связи" if is_form else "Чат" if card.source == "lia" else card.source,
                    "Сотрудник": owner}
            cold = next((found for _, t in guest if (found := cold_signal(t))), "")
            if cold:
                cold_rows.append({**info, "Суть": cold[:240]})
            signals = service_signals(body)
            for tag, text in signals.items():
                last = max((i for i, t in guest if tag in service_signals(t)), default=-1)
                status = (service_state(tag, [t for i, t in staff if i > last])
                          if export.complete and card.number in complete_cards else "Нужно сверить")
                service_rows.append({**info, "Тип": tag, "Итог": status, "Суть": text[:240]})
            if card.source == "lia" and export.complete and card.number in complete_cards:
                mixed = bool(topics(body) - {"Опоздание"} or cold or signals or mentions_nondelivery(body))
                result = late_coupon(body, [t for _, t in staff], mixed=mixed)
                if result and card.number not in CONFIRMED_NOT_COMPLAINT:
                    coupon_rows.append({**info, "Категория": "Опоздание с купоном",
                        "Суть": "Предложен или выдан купон за опоздание", "Почему": result[1], "Итог": REVIEW,
                        "Жалоба в отчёте": "Да", "Строка журнала ОС": None, "Компенсация подтверждена": "",
                        "Битрикс": "Передача не подтверждена", "Записи CSV Битрикса": "",
                        "_case_key": f"{card.number}:late_coupon", "_guest_result": result, "_transferred": False})
        if card.source not in ("lia", FORM_SOURCE):
            limitations[CHANNEL_SKIPPED] += 1
            speed.append(_excluded_speed(card, "Другой канал — время не измеряем"))
            continue
        rest = restaurant_number(card, restaurants)
        if is_form:
            limitations[CHANNEL_SKIPPED] += 1
            speed.append(_excluded_speed(card, "Форма обратной связи — время не измеряем"))
            if mentions_nondelivery(form_context(card)):
                key = rest if rest is not None else "Не определён"
                nondelivery[(card.city, key)].add(card.number)
        else:
            complete = export.complete and card.number in complete_cards
            messages = active_messages(card, cutoff)
            if any((guest_turn(m) or m.kind == "staff" and m.author in c.OS_CRM_ACCOUNTS)
                   and mentions_nondelivery(m.text) for m in messages):
                key = rest if rest is not None else f"Не определён (CRM ID {card.restaurant_id})" if card.restaurant_id else "Не определён"
                nondelivery[(card.city, key)].add(card.number)
            farewell_status, _, _ = farewell(card, messages, complete)
            if farewell_status != FAREWELL_SKIP:
                farewells["total"] += 1
                farewells["with_farewell"] += farewell_status == FAREWELL_OK
            waits = kpi_waits(card.messages, cutoff)
            if waits and complete:
                t, answer, operator, minutes = waits[0]
                subsequent = [w for w in waits[1:] if w[1]]
                for pos, (opened, replied, author, working) in enumerate(waits):
                    actual = c.OS_CRM_ACCOUNTS.get(author, "Другой оператор") if replied else assigned_name
                    entry = {"Тикет": card.number, "Город": card.city, "Ресторан №": rest,
                             "Ответ": "Первый" if pos == 0 else "Повторный",
                             "Начало ожидания, МСК": _stamp(opened), "Ответ, МСК": _stamp(replied),
                             "Оператор": actual or "Не указан", "Ожидание, мин": round(working, 4)}
                    all_waits.append(entry)
                    if not replied:
                        unanswered.append(entry)
                        continue
                    if working > DELAY_MIN:
                        delays.append(entry)
                    counts = by_operator[actual]
                    if pos == 0:
                        counts["first"] += 1
                        counts["timely"] += working <= FIRST_TARGET
                        counts["first_minutes"] += working
                    else:
                        counts["repeat"] += 1
                        counts["minutes"] += working
                speed.append({"Тикет": card.number, "Дата": card.created.date().isoformat(), "Город": card.city,
                              "Учет скорости": "Первый ответ получен" if answer else "Первый ответ не найден",
                              "Первое сообщение, МСК": _stamp(t), "Первый ответ, МСК": _stamp(answer),
                              "Первый ответил": c.OS_CRM_ACCOUNTS.get(operator, "Другой оператор" if operator else "—"),
                              "Первый ответ, мин": round(minutes, 2) if answer else None,
                              FIRST_FLAG: (minutes <= FIRST_TARGET) if answer else False if minutes > FIRST_TARGET else None,
                              "Последующих ответов": len(subsequent),
                              "Среднее время повторного ответа, мин":
                                  round(mean(w[3] for w in subsequent), 2) if subsequent else None,
                              "_repeat_minutes": round(sum(w[3] for w in subsequent), 4),
                              "Открытое ожидание, мин": round(waits[-1][3], 2) if not waits[-1][1] else None})
            elif not complete:
                limitations[INCOMPLETE] += 1
                speed.append(_excluded_speed(card, "Неполная история — вне расчёта"))
            else:
                limitations[NO_WAIT] += 1
                speed.append(_excluded_speed(card, "Нет измеримого ожидания"))
        journal, covered, gaps, missing = sources[card.city]
        evidence = bitrix_matches.get(card.number)
        if evidence and assigned_to[(card.city, evidence.transfer.ref)] != 1:
            evidence = None
        if is_form:
            status, reason, award, row = assess_form(card, journal, restaurants, gaps, missing, evidence)
            topic_hint = topics(form_context(card)) - {"Опоздание"}
        else:
            status, reason, award, row = assess(card, journal, covered, complete, restaurants, gaps, missing, evidence)
            topic_hint = topics(complaint_context(card)) - {"Опоздание"}
        phone = complaint_phone(card)
        # Evidence of a complaint is distinct from evidence of its outcome.
        complaint = status in {SOLVED, UNSOLVED, ENTRY} or (
            status not in NOT_EVALUATED and (bool(topic_hint) or bool(evidence) or row is not None)
        )
        body = form_context(card) if is_form else complaint_context(card)
        late_signal = status == DELIVERY_DELAY or "Опоздание" in topics(body) or (
            not is_form and any(m.kind == "staff" and m.author in c.OS_CRM_ACCOUNTS and is_delay_template(m.text)
                                for m in active_messages(card, cutoff)))
        if late_signal and card.number not in CONFIRMED_NOT_COMPLAINT:
            late.append({"Тикет": card.number, "Город": card.city, "Ресторан №": rest,
                         "Дата": card.created.date().isoformat(),
                         "Канал": "Форма обратной связи" if is_form else "Чат",
                         "Уточнение": "Есть другая жалоба" if complaint else "Только опоздание"})
        if evidence and complaint:
            chat_result = "Передано в ресторан; " + (evidence.outcome or "итог не подтверждён")
            refs = "передача: " + evidence.transfer.ref
            if evidence.reply:
                refs += "; итог: " + evidence.reply.ref
        else:
            chat_result = "Передача не подтверждена" if card.city in bitrix else "Нет выгрузки для сверки"
            refs = ""
        training_body = body if is_form else "\n".join(m.text for m in msg_active if guest_turn(m))
        template = inquiry_template(training_body)
        blocked = bool(
            bitrix_matches.get(card.number) or (card.city, card.number) in bitrix_ticket_refs
            or any(abs((r[1] - card.created.date()).days) <= 1 for r in (journal or {}).get(phone, ()))
            or late_signal or mentions_nondelivery(body) or cold_signal(body) or service_signals(body)
        ) if template else False
        resolution.append({"Тикет": card.number, "Телефон гостя": "+" + phone if phone else "Не найден",
                           "Город": card.city, "Ресторан №": rest, "Дата": card.created.date().isoformat(),
                           "Итог": status, "Почему": reason, "Компенсация подтверждена": award,
                           "Строка журнала ОС": row, "Жалоба в отчёте": "Да" if complaint else "Нет",
                           "Битрикс": chat_result, "Записи CSV Битрикса": refs,
                           "Канал": "Форма обратной связи" if is_form else "Чат",
                           "Сотрудник": (c.OS_BITRIX_AUTHORS.get(evidence.transfer.author, "") if evidence else "")
                                       or assigned_name or (next(iter(named)) if len(named) == 1 else ""),
                           "_transferred": bool(complaint and evidence),
                           "_complete": True if is_form else complete,
                           "_learning_template": template, "_learning_blocked": blocked})
    from report.os_kpi_cases import reconcile_cases
    resolution, complaint_totals = reconcile_cases(
        resolution, cards, sources, bitrix, bitrix_matches, assigned_to, restaurants, start, end)
    resolution.extend(coupon_rows)
    complaint_totals["complaints"] += len(coupon_rows)
    complaint_totals["solved"] += sum(r["_guest_result"][0] == SOLVED for r in coupon_rows)
    operator_rows = []
    for name in c.EMPLOYEES + sorted(set(by_operator) - set(c.EMPLOYEES)):
        data = by_operator[name]
        mine = [r for r in resolution if r["Сотрудник"] == name and r["Жалоба в отчёте"] == "Да"]
        first, repeat = data["first"], data["repeat"]
        operator_rows.append({
            "Сотрудник": name, "Первых ответов": first,
            "Обращений": sum(name in owners for owners in participants.values()),
            "Без ответа": sum(r["Оператор"] == name for r in unanswered),
            "Ответ дольше 10 мин (обращений)": len({(r["Город"], r["Тикет"]) for r in delays if r["Оператор"] == name}),
            "Жалоб": len(mine), "Передано в ресторан": sum(r.get("_transferred", False) for r in mine),
            "Решено": sum(r["Итог"] == SOLVED for r in mine),
            "Среднее время ответа, мин": round((data["first_minutes"] + data["minutes"]) / (first + repeat), 2)
                if first + repeat else None,
            "Из них ≤10 мин": data["timely"], "Последующих ответов": data["repeat"],
            "Среднее время первого ответа, мин": round(data["first_minutes"] / data["first"], 2) if data["first"] else None,
            "Среднее ожидание следующего ответа, мин":
                round(data["minutes"] / data["repeat"], 2) if data["repeat"] else None,
        })
    delays.sort(key=lambda row: (-row["Ожидание, мин"], row["Тикет"]))
    restaurant_rows = [{"Город": key[0], "Номер ресторана": str(key[1]), "Количество тикетов": len(nondelivery[key]),
                        "Номера тикетов": ", ".join(str(n) for n in sorted(nondelivery[key]))}
                       for key in sorted(nondelivery, key=lambda x: (x[0], not isinstance(x[1], int), x[1]))]
    journal_notes = {
        location: missing or (None if covered else "Не подтверждено, что журнал полный за выбранные даты")
        for location, (_, covered, _, missing) in sources.items()
    }
    bitrix_notes = {}
    for location in selected:
        if location not in bitrix_supplied:
            bitrix_notes[location] = "выгрузка Битрикса не загружена"
        elif not bitrix.get(location):
            bitrix_notes[location] = "в CSV не прочитались сообщения"
        else:
            times = [r.time.date() for r in bitrix[location]]
            if min(times) > start or max(times) < end:
                bitrix_notes[location] = "сообщения не доходят до границ выбранного периода"
    if details is not None:
        for location, (journal, _, _, _) in sources.items():
            for phone, values in (journal or {}).items():
                for number, day, rest, category, comment, _ in values:
                    if not category.startswith(("опоздан", "задержк")) or not start <= day <= end:
                        continue
                    linked = [r for r in late if r["Город"] == location and r["Ресторан №"] == rest
                              and r["Дата"] == day.isoformat() and any(
                                  card.number == r["Тикет"] and card.city == location and complaint_phone(card) == phone
                                  for card in cards)]
                    if len(linked) == 1:
                        linked[0]["Строка журнала ОС"] = number
                    else:
                        late.append({"Тикет": None, "Город": location, "Ресторан №": rest, "Дата": day.isoformat(),
                                     "Канал": "Журнал ОС", "Строка журнала ОС": number,
                                     "Уточнение": "Связанный тикет не подтверждён"})
        late.sort(key=lambda r: (r["Дата"], r["Город"], r["Тикет"] or 0))
        details.update(unanswered=unanswered, waits=all_waits, late=late, load_messages=load_messages,
                       participants=participants, card_notes=card_notes, coverage=list(export.warnings),
                       complete=export.complete, excluded=len(export.excluded), start=start, end=end,
                       cold=cold_rows, service=service_rows)
    return (speed, resolution, dict(limitations), operator_rows, delays, farewells, restaurant_rows, journal_notes,
            complaint_totals, bool(bitrix), bitrix_notes, bitrix_warnings)

