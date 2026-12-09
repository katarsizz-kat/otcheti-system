"""Reconcile complaint cases, while the CRM ticket remains the unit of contact volume."""
from collections import Counter, defaultdict
from datetime import timedelta
import hashlib
import re

from report.os_kpi_special import cold_signal, service_signals


LABELS = {
    "Комплектация": "Перепутанные/недовезённые позиции",
    "Приготовление": "Ошибка в приготовлении",
    "Качество": "Жалоба на продукт",
    "Сервис": "Жалоба на сервис",
}


def journal_category(row):
    name = row[3]
    if name.startswith(("опоздан", "задержк", "недоставк")):
        return None
    if "приготовлен" in name:
        return "Приготовление"
    if re.search(r"комплект|перепут|недовез|недолож|не довез", name):
        return "Комплектация"
    if "сервис" in name or "обслужив" in name:
        return "Сервис"
    if "продукт" in name or "качеств" in name:
        if cold_signal(row[4]) or service_signals(row[4]):
            from report.os_kpi_pilot import topics
            if "Качество" not in topics(row[4]):
                return None
        return "Качество"
    return None


def case_key(phone, row):
    signature = "|".join(map(str, (phone, *row[1:5])))
    return hashlib.sha256(signature.encode("utf-8")).hexdigest()[:20]


def issue_terms(text, k):
    return k.terms(text) - {"сегод", "вчера", "добры", "оформ", "заказ", "курье", "доста", "время", "отвеч",
                            "пожал", "други", "сдела", "откро", "связа", "ответ", "вопро"}


def case_support(text, row, siblings, k):
    own = issue_terms(row[4], k)
    other = set().union(*(issue_terms(r[4], k) for r in siblings if r[0] != row[0]))
    specific = (own - other) & issue_terms(text, k)
    category = journal_category(row)
    other_cats = {journal_category(r) for r in siblings if r[0] != row[0]}
    return bool(specific) or bool(category and category not in other_cats and category in k.topics(text))


def bitrix_case(rows, *, phone, record, siblings, k, allowed, preferred=None, exact_ticket=None):
    if not record[2]:
        return None
    candidates = []
    for msg in rows:
        if not msg.operator or (allowed is not None and msg.ref not in allowed):
            continue
        if not (record[1] - timedelta(days=1) <= msg.time.date() <= record[1] + timedelta(days=1)):
            continue
        if msg.rests != {record[2]}:
            continue
        if msg.phones != {phone} and not (exact_ticket is not None and exact_ticket in msg.tickets):
            continue
        if case_support(msg.text, record, siblings, k):
            candidates.append(msg)
    if preferred:
        exact = [m for m in candidates if m.ref == preferred.transfer.ref]
        if exact:
            return exact[0]
    return candidates[0] if len(candidates) == 1 else None


def independent_signals(card, k):
    """Split only explicit, separately worded complaint categories.
    
    Several keywords in one description can describe the same problem.
    Repeated statements in a category do not create another case on their own.
    """
    if card.source == k.FORM_SOURCE:
        texts = [k.form_context(card)]
    else:
        texts = [m.text for m in k.active_messages(card) if k.guest_turn(m)]
    signals = {}
    for text in texts:
        raw = str(text or "").lower().replace("ё", "е")
        for unit in re.split(r"[.!?;\n]+|\b(?:а еще|и еще|кроме того|к тому же)\b", raw):
            unit = k.NOT_DELIVERED.sub(" ", k.norm(unit)).strip()
            tags = k.topics(unit) - {"Опоздание"}
            if len(tags) == 1 and len(issue_terms(unit, k)) >= 2:
                tag = next(iter(tags))
                signals.setdefault(tag, unit)
    return signals


def split_unrecorded(base, card, signals, tags, k):
    for tag in tags:
        desc = signals[tag]
        yield {**base, "Категория": LABELS[tag], "Суть": desc[:180], "Итог": k.REVIEW,
               "Почему": "Отдельная проблема в обращении; отдельная запись и исход не подтверждены",
               "Жалоба в отчёте": "Да", "Строка журнала ОС": None,
               "Компенсация подтверждена": "", "Битрикс": "Передача именно этой жалобы не подтверждена",
               "Записи CSV Битрикса": "", "_transferred": False, "_journal_solution": False,
               "_case_key": f"{card.number}:crm:{tag}", "_guest_result": None}


def reconcile_cases(resolution, cards, sources, bitrix, matches, assigned, restaurants, start, end):
    """Use clear links or keep the separate sources visible without guessing outcomes."""
    from report import os_kpi_pilot as k
    from report.os_kpi_outcomes import message_result
    cards = {(c.city, c.number): c for c in cards}
    by_row = defaultdict(list)
    candidates = defaultdict(list)
    registered, weak_claims = {}, set()
    for city, (journal, _, _, _) in sources.items():
        for phone, values in (journal or {}).items():
            for record in values:
                if journal_category(record):
                    registered.setdefault((city, case_key(phone, record)), (phone, record))
    text_for = {}
    for base in resolution:
        loc, ticket = base["Город"], base["Тикет"]
        card = cards[loc, ticket]
        phone = k.complaint_phone(card)
        form = card.source == k.FORM_SOURCE
        body = k.form_context(card) if form else k.complaint_context(card)
        text_for[loc, ticket] = (body, phone)
        if base["Итог"] in k.NOT_EVALUATED and base["Итог"] != k.NO_COMPLAINT_SIGNAL:
            # Respect the owner's explicitly excluded tickets and pure logistics.
            continue
        lookup = sources[loc][0] or {}
        pool = {}
        for record in lookup.get(phone, ()):
            if (journal_category(record) and record[2] is not None and record[2] == base["Ресторан №"]
                    and abs((record[1] - card.created.date()).days) <= 1):
                pool.setdefault(case_key(phone, record), record)
        evidence = matches.get(ticket)
        if evidence and assigned[(loc, evidence.transfer.ref)] != 1:
            evidence = None
        context = " ".join((body, evidence.transfer.text if evidence else ""))
        for key, record in pool.items():
            direct = (base["Строка журнала ОС"] == record[0] and
                      base["Итог"] in {k.SOLVED, k.UNSOLVED, k.ENTRY})
            supported = case_support(context, record, list(pool.values()), k)
            if direct or supported:
                by_row[loc, key].append((ticket, direct))
                candidates[loc, ticket].append((key, record))
            elif (base["Итог"] == k.REVIEW and base["Строка журнала ОС"] == record[0]
                  and len(pool) == 1 and record[1] == card.created.date()):
                # An exact phone/day/restaurant combination may be a single
                # complaint, but without the topic never infer its outcome.
                by_row[loc, key].append((ticket, False))
                candidates[loc, ticket].append((key, record))
                weak_claims.add((loc, ticket, key))
    owners = {}
    for key, claims in by_row.items():
        likely = [ticket for ticket, direct in claims if direct]
        if len(claims) == 1:
            owners[key] = claims[0][0]
        elif len(likely) == 1:
            owners[key] = likely[0]
    out, used = [], set()
    for base in resolution:
        loc, ticket = base["Город"], base["Тикет"]
        card = cards[loc, ticket]
        body, phone = text_for[loc, ticket]
        owned = [(key, record) for key, record in candidates[loc, ticket]
                 if owners.get((loc, key)) == ticket]
        hints = k.topics(body) - {"Опоздание"}
        signals = independent_signals(card, k) if base["Жалоба в отчёте"] == "Да" or owned else {}
        cat = LABELS[next(iter(hints))] if len(hints) == 1 else (
            " / ".join(LABELS[x] for x in sorted(hints)) if hints else "Тема требует уточнения")
        if not owned:
            # Several CRM cards may be about one journal record. Do not count
            # the same problem twice or transfer its outcome between tickets.
            competing = [key for key, _ in candidates[loc, ticket]]
            if competing:
                if any(owners.get((loc, key)) is None for key in competing):
                    out.append({**base, "Итог": k.REVIEW, "Жалоба в отчёте": "Нет",
                                "Почему": "Одна запись журнала подходит к нескольким тикетам; нужно сверить",
                                "Категория": cat, "Сотрудник": "", "_transferred": False,
                                "Строка журнала ОС": None})
                continue
            if len(signals) > 1:
                out.extend(split_unrecorded(base, card, signals, signals, k))
            else:
                evidence = matches.get(ticket)
                if evidence and assigned[(loc, evidence.transfer.ref)] != 1:
                    evidence = None
                safe = (base.get("_complete") and base["Канал"] == "Чат" and len(hints) <= 1
                        and not any(word in base["Почему"] for word in
                                    ("Несколько записей", "не подтверждена суть", "другим рестораном", "другая тема")))
                result = message_result(k.active_messages(card), evidence) if safe else None
                out.append({**base, "Категория": cat, "Сотрудник": base.get("Сотрудник", ""),
                            "_guest_result": result})
            continue
        evidence = matches.get(ticket)
        if evidence and assigned[(loc, evidence.transfer.ref)] != 1:
            evidence = None
        rest = base["Ресторан №"]
        is_form = card.source == k.FORM_SOURCE
        peers = [r for _, r in owned]
        # The same issue recorded twice with identical substantive data was
        # deduplicated above. Different journal descriptions keep separate cases.
        for key, record in owned:
            used.add((loc, key))
            status, reason = base["Итог"], base["Почему"]
            award = base["Компенсация подтверждена"]
            guest_result = None
            transfer = evidence.transfer if evidence and len(owned) == 1 else bitrix_case(
                bitrix.get(loc, ()), phone=phone, record=record, siblings=peers, k=k, allowed=None,
                preferred=evidence, exact_ticket=ticket)
            if (loc, ticket, key) in weak_claims:
                status, award = k.REVIEW, ""
                reason = "Телефон, дата и ресторан совпали, но не подтверждена суть жалобы"
            elif is_form:
                status = k.SOLVED if record[5] else k.UNSOLVED
                reason = "Форма: в журнале ОС " + ("заполнено" if record[5] else "пустое") + " поле «Решение»"
                award = ""
            elif len(owned) > 1:
                relevant = [m for m in k.active_messages(card) if m.kind == "staff"
                            and case_support(m.text, record, peers, k)]
                direct_award = k.compensation(relevant)
                matched_outcome = bool(evidence and transfer and transfer.ref == evidence.transfer.ref
                    and evidence.reply and case_support(evidence.reply.text, record, peers, k)
                    and evidence.outcome == "компенсация гостю подтверждена")
                if direct_award is True or matched_outcome:
                    status = k.SOLVED if record[5] else k.ENTRY
                    reason = ("Компенсация по этой жалобе подтверждена; решение записано" if record[5]
                              else "Компенсация по этой жалобе подтверждена, но поле «Решение» пустое")
                    award = "Да"
                else:
                    status, award = k.REVIEW, ""
                    reason = ("В журнале есть решение, но компенсацию нельзя однозначно отнести к этой жалобе"
                              if record[5] else "Поле «Решение» пустое; сверить исход именно этой жалобы")
            elif base["Строка журнала ОС"] != record[0] and status != k.SOURCE_REVIEW:
                journal, covered, gaps, missing = sources[loc]
                status, reason, award, _ = k.assess(
                    card, {phone: [record]}, covered, base.get("_complete", True), restaurants, gaps, missing, evidence)
                if status in k.NOT_EVALUATED:
                    status, reason = k.REVIEW, "Жалоба есть в журнале ОС; требуется сверить исход"
            if not is_form and base.get("_complete") and (loc, ticket, key) not in weak_claims:
                text = k.active_messages(card)
                permit_whole = len(owned) == 1 and len(signals) <= 1 and len(hints) <= 1
                scoped = text if permit_whole else [m for m in text if m.kind == "staff"
                                                     and case_support(m.text, record, peers, k)]
                relevant_evidence = evidence if permit_whole or (
                    evidence and transfer and transfer.ref == evidence.transfer.ref and evidence.reply
                    and case_support(evidence.reply.text, record, peers, k)) else None
                guest_result = message_result(scoped, relevant_evidence)
            if transfer:
                handoff = "Передано в ресторан"
                refs = "передача: " + transfer.ref
                operator = k.c.OS_BITRIX_AUTHORS.get(transfer.author, "") or base.get("Сотрудник", "")
            else:
                handoff = "Передача не подтверждена" if loc in bitrix else "Нет выгрузки для сверки"
                refs, operator = "", base.get("Сотрудник", "")
            item = {**base, "Категория": LABELS[journal_category(record)], "Суть": record[4],
                    "Итог": status, "Почему": reason, "Компенсация подтверждена": award,
                    "Строка журнала ОС": record[0], "Жалоба в отчёте": "Да", "Сотрудник": operator,
                    "Битрикс": handoff, "Записи CSV Битрикса": refs, "_transferred": bool(transfer),
                    "_journal_solution": record[5], "_journal_date": record[1], "_guest_result": guest_result}
            if len(owned) > 1:
                item["_case_key"] = f"{ticket}:{key}"
            out.append(item)
        # A clearly distinct problem with no journal row still needs review.
        # Do not split further when two journal entries already explain the topics.
        if len(owned) == 1 and len(signals) > 1:
            additional = [tag for tag in signals if tag != journal_category(owned[0][1])]
            if len(additional) < len(signals):
                out.extend(split_unrecorded(base, card, signals, additional, k))

    siblings_by_key = defaultdict(list)
    for (loc, _), (phone, record) in registered.items():
        siblings_by_key[loc, phone, record[2]].append(record)
    for (loc, key), (phone, record) in registered.items():
        if (loc, key) in used or not start <= record[1] <= end:
            continue
        siblings = [r for r in siblings_by_key[loc, phone, record[2]]
                    if abs((r[1] - record[1]).days) <= 1]
        transfer = bitrix_case(bitrix.get(loc, ()), phone=phone, record=record, siblings=siblings, k=k, allowed=None)
        reason = "Жалоба есть в журнале ОС, связанный тикет CRM не подтверждён"
        if (loc, key) in by_row:
            reason = "Жалоба есть в журнале ОС, подходит несколько тикетов CRM"
        out.append({"Тикет": None, "Телефон гостя": "+" + phone, "Город": loc, "Ресторан №": record[2],
                    "Дата": record[1].isoformat(), "Категория": LABELS[journal_category(record)],
                    "Суть": record[4], "Итог": k.REVIEW, "Почему": reason,
                    "Компенсация подтверждена": "", "Строка журнала ОС": record[0],
                    "Жалоба в отчёте": "Да", "Битрикс": "Передано в ресторан" if transfer else (
                        "Передача не подтверждена" if loc in bitrix else "Нет выгрузки для сверки"),
                    "Записи CSV Битрикса": "передача: " + transfer.ref if transfer else "",
                    "Канал": "Журнал ОС", "Сотрудник": k.c.OS_BITRIX_AUTHORS.get(transfer.author, "") if transfer else "",
                    "_case_key": f"journal:{key}", "_transferred": bool(transfer), "_journal_solution": record[5],
                    "_journal_date": record[1]})
    totals = Counter()
    for r in out:
        if r["Жалоба в отчёте"] == "Да":
            totals["complaints"] += 1
            totals["solved"] += r["Итог"] == k.SOLVED
            totals["transferred"] += bool(r.get("_transferred"))
            journal_date = r.get("_journal_date")
            if journal_date and start <= journal_date <= end:
                totals["registered"] += 1
                totals["journal_solutions"] += bool(r.get("_journal_solution"))
    return out, totals
