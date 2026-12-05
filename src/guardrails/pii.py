"""Виявлення й маскування персональних даних (кейс 4, крок 3).

Маскуємо ДО виклику моделі (провайдер не бачить даних) і ДО запису в логи, trace, кеш і статуси задач.
Готові бібліотеки (Presidio тощо) не знають українських форматів, тому правила свої:

- телефон України: +380XXXXXXXXX у будь-якому записі (пробіли, дефіси, дужки) і національний 0XX XXX XX XX;
- ІПН (РНОКПП) — 10 цифр з контрольною цифрою: перевіряємо її, щоб не маскувати випадкові 10-значні числа
  (номер збірки, timestamp);
- номер картки — 13–19 цифр з перевіркою Луна;
- IBAN України — UA + 27 цифр;
- email.

Маски нумеровані в межах тексту ([PHONE_1], [PHONE_2]…): модель бачить, що це різні телефони, але не бачить їх.
"""

import re
from dataclasses import dataclass, field

EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
IBAN_UA = re.compile(r"\bUA\d{2}(?:\s?\d){25}\b", re.IGNORECASE)
# +380 / 380 / 0 і далі 9 цифр з можливими роздільниками; (?<!\d) — не середина довшого числа
PHONE_UA = re.compile(r"(?<![\w+])(?:\+?38\s?)?\(?0\)?\s?\(?\d{2}\)?[\s-]?\d{3}[\s-]?\d{2}[\s-]?\d{2}(?!\d)")
# кандидати в ІПН і картки; не частина версії чи дати (1.5.2, 2026.08) — але крапка в кінці речення не заважає
DIGITS = re.compile(r"(?<!\d)(?<!\d\.)\d(?:[ -]?\d){9,18}(?!\d)(?!\.\d)")


def ipn_valid(s: str) -> bool:
    """Контрольна цифра РНОКПП: (Σ dᵢ·wᵢ mod 11) mod 10 = d₁₀, ваги -1, 5, 7, 9, 4, 6, 10, 5, 7."""
    if len(s) != 10 or not s.isdigit():
        return False
    w = (-1, 5, 7, 9, 4, 6, 10, 5, 7)
    return sum(int(d) * k for d, k in zip(s, w)) % 11 % 10 == int(s[9])


def luhn_valid(s: str) -> bool:
    if not 13 <= len(s) <= 19 or not s.isdigit():
        return False
    total = 0
    for i, d in enumerate(reversed(s)):
        n = int(d) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


@dataclass
class Masked:
    text: str
    found: dict[str, int] = field(default_factory=dict)   # тип → скільки знайдено (у метрики й trace — без значень)


def mask(text: str) -> Masked:
    if not text:
        return Masked(text or "")
    found: dict[str, int] = {}
    seen: dict[tuple[str, str], str] = {}

    def token(kind: str, value: str) -> str:
        digits = re.sub(r"\D", "", value)
        if kind == "PHONE":
            digits = digits[-9:]          # +380671234567 і 0671234567 — той самий номер, та сама маска
        key = (kind, digits or value.lower())
        if key not in seen:
            found[kind] = found.get(kind, 0) + 1
            seen[key] = f"[{kind}_{found[kind]}]"
        return seen[key]

    # порядок важливий: IBAN і email → картки (довгі, Луна) → телефони (0… / +380…) → ІПН (10 цифр з контрольною).
    # Телефон 0XXXXXXXXX теж має 10 цифр і з імовірністю 1/10 проходить контрольну ІПН — тому телефони раніше.
    text = IBAN_UA.sub(lambda m: token("IBAN", m.group()), text)
    text = EMAIL.sub(lambda m: token("EMAIL", m.group()), text)

    def card(m: re.Match) -> str:
        return token("CARD", m.group()) if luhn_valid(re.sub(r"\D", "", m.group())) else m.group()

    def ipn(m: re.Match) -> str:
        return token("IPN", m.group()) if ipn_valid(re.sub(r"\D", "", m.group())) else m.group()
    text = DIGITS.sub(card, text)
    text = PHONE_UA.sub(lambda m: token("PHONE", m.group()), text)
    text = DIGITS.sub(ipn, text)
    return Masked(text, found)


def mask_text(text: str) -> str:
    return mask(text).text


def mask_obj(obj):
    """Рекурсивно маскує всі рядки в dict/list (trace, результат агента) перед записом у логи, кеш, Redis."""
    if isinstance(obj, str):
        return mask_text(obj)
    if isinstance(obj, dict):
        return {k: mask_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [mask_obj(v) for v in obj]
    return obj
