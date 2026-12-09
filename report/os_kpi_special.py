"""Separate operational cases; use only explicit, local report rules."""
import re

COLD = re.compile(r"\b(?:холодн\w*|остывш\w*)\s+(?:(?:уже|совсем|всю|эту)\s+){0,3}(?:пицц|заказ|ед|блюд)\w*"
                  r"|\b(?:пицц|заказ|ед|блюд)\w*[^.!?;]{0,30}\b(?:холодн\w*|остыл\w*)\b"
                  r"|\bостыл\w*\s+(?:пицц|заказ|ед|блюд)\w*"
                  r"|\b(?:пицц|заказ)\w*[^.!?;]{0,20}\b(?:еле|едва)\s+тепл\w*")
COLD_HYPOTHETICAL = re.compile(r"\b(?:если|может|не хочу есть|вы решили доставить|есть мы не хотим|наверное|будет|привезут)\b")
MONEY = re.compile(r"\bденьг\w*[^.!?;]{0,35}\b(?:не вернул\w*|не поступил\w*|не возвратил\w*)"
                   r"|\b(?:дважды|два раза|повторно)\s+списал\w*|\bсписал\w*[^.!?;]{0,35}\b(?:дважды|два раза|за два|за 2)\b"
                   r"|\bвозврат\w*[^.!?;]{0,24}\b(?:не приш[её]л|не поступил|не получил\w*)"
                   r"|\bне вернул\w*[^.!?;]{0,24}\bденьг\w*")
TECH = re.compile(r"\bне (?:получаетс\w*|могу|уда[её]тся)\s+(?:войти|оплатить|оформить заказ)"
                  r"|\bне (?:приход|приш)[а-яё]*\s+(?:смс[- ]?)?код\w*"
                  r"|\b(?:сайт|приложени\w*|оплата)\s+не (?:работа\w*|проход\w*|открыва\w*)"
                  r"|\b(?:товар|позици\w*|пицц\w*)[^.!?;]{0,35}\bне добавля\w*[^.!?;]{0,24}\bкорзин\w*")
PROMO = re.compile(r"\bпромо[- ]?код\w*[^.!?;]{0,36}\bне (?:работа\w*|применя\w*|срабатыва\w*)"
                   r"|\bне (?:работа\w*|применя\w*|срабатыва\w*)[^.!?;]{0,24}\bпромо[- ]?код\w*")
PROMO_GENERIC = re.compile(r"\b(?:рожден|именин)\w*|\b(?:условия|как применить)\b")
LATE = re.compile(r"\b(?:опозда\w*|задерж\w*|не доставили вовремя|вовремя не достав\w*|позже обещан\w*)\b")
COUPON = r"\bкупон\w*\b"
COUPON_ACTION = re.compile(
    r"\b(?:предлага\w*|предлож\w*|подар\w*|дадим|выда\w*|отправ\w*|вышл\w*|дарим|готовы|можем)\b[^.!?;]{0,85}" + COUPON
    + r"|\b(?:ваш купон|купон для вас)\s*[:–—-]")
COUPON_DONE = re.compile(r"\b(?:выдали|отправили|выслали|подарили|дарим)\b[^.!?;]{0,70}" + COUPON
                         + r"|\b(?:ваш купон|купон для вас)\s*[:–—-]")
NEGATION = re.compile(r"\b(?:не можем|не сможем|не выда\w*|не отправ\w*|не положен\w*|если|когда)\b")
REASON_LATE = re.compile(r"\b(?:за|из-за|в связи с)\s+(?:это\w*\s+)?(?:опоздан\w*|задержк\w*)\b")
CONFIRMED = {
    "Оплата и возврат": re.compile(r"\b(?:деньг\w*|средств\w*)\s+(?:вернул\w*|поступил\w*)\b|\bвернули (?:вам )?(?:деньг\w*|средств\w*)"),
    "Технический сбой": re.compile(r"\b(?:ошибк\w* исправили|сбой устран[её]н|оплата прошла|получилось оплатить|получилось оформить заказ)\b"),
    "Сбой промокода": re.compile(r"\b(?:промо[- ]?код\w* (?:заработал|применилс[яь])|исправили ошибку с промо[- ]?кодом)\b"),
}


def sentences(text):
    return [s.strip() for s in re.split(r"[.!?;\n]+", str(text or "").lower().replace("ё", "е")) if s.strip()]


def cold_signal(text):
    return next((s for s in sentences(text) if COLD.search(s) and not COLD_HYPOTHETICAL.search(s)), "")


def service_signals(text):
    result = {}
    birthday_or_terms = PROMO_GENERIC.search(str(text or "").lower().replace("ё", "е"))
    for s in sentences(text):
        for label, rule in (("Оплата и возврат", MONEY), ("Технический сбой", TECH), ("Сбой промокода", PROMO)):
            if rule.search(s) and not (label == "Сбой промокода" and birthday_or_terms):
                result.setdefault(label, s)
    return result


def late_coupon(guest, staff, *, mixed=False):
    if not LATE.search(guest.lower().replace("ё","е")):
        return None
    for quote in reversed(staff):
        # The standard delay policy is never a particular coupon offer.
        if re.search(r"45\s*мин", quote) and re.search(r"60\s*мин", quote) and "%" in quote:
            continue
        for line in sentences(quote):
            if COUPON_ACTION.search(line) and not NEGATION.search(line) and (
                    not mixed or REASON_LATE.search(line)):
                if COUPON_DONE.search(line):
                    return "Решено", "Оператор выдал купон за опоздание"
                return "В работе", "Оператор предложил купон за опоздание, выдача не подтверждена"
    return None


def service_state(kind, after):
    for text in after:
        for s in sentences(text):
            if re.search(r"\b(?:не|если|когда)\b", s):
                continue
            if CONFIRMED[kind].search(s):
                return "Решено"
    return "Нужно решить"
