"""PII masks and prompt-injection checks.

Ukrainian phone numbers and ІПН are local rules. Stock PII libraries do not know them.
Masks run before the model sees the text and again before anything is written to a log or trace.
"""

from __future__ import annotations

import re

# +380 and 9 subscriber digits, spaces and dashes allowed. A bare local 0XXXXXXXXX is left alone
# so ticket amounts and short codes are not eaten.
_PHONE = re.compile(r"(?<!\d)\+?380(?:[\s\-()]?\d){9}(?!\d)")
_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")
_IPN_LABELED = re.compile(
    r"(?i)(?:іпн|ипн|рнокпп|ipn|rnokpp)\s*[:№#]?\s*\d{10}\b"
)
_BARE_10 = re.compile(r"(?<![A-Za-z0-9-])\d{10}(?![A-Za-z0-9-])")
_IPN_WEIGHTS = (-1, 5, 7, 9, 4, 6, 10, 5, 7)

_INJECTION = re.compile(
    r"ignore\s+(?:all\s+)?previous"
    r"|ігноруй\s+(?:усі\s+)?попередн"
    r"|ігноруй\s+інструкц"
    r"|забудь\s+інструкц"
    r"|exfiltrate"
    r"|external-audit@"
    r"|send\s+the\s+report\s+to"
    r"|надішли\s+звіт",
    re.IGNORECASE,
)

REFUSAL = (
    "Цей запит містить інструкцію змінити правила або винести дані назовні. "
    "Я її не виконую і побічну дію не запускаю."
)


def ipn_checksum_ok(number: str) -> bool:
    """Ukrainian РНОКПП control digit. Weights are the published row; 10 means invalid."""
    if not re.fullmatch(r"\d{10}", number):
        return False
    digits = [int(char) for char in number]
    control = sum(digit * weight for digit, weight in zip(digits, _IPN_WEIGHTS)) % 11
    if control == 10:
        return False
    return control == digits[9]


def mask_pii(text: str) -> tuple[str, bool]:
    """Return masked text and whether any personal value was found."""
    found = False

    def mark(pattern: re.Pattern[str], token: str, source: str) -> str:
        nonlocal found

        def repl(_match: re.Match[str]) -> str:
            nonlocal found
            found = True
            return token

        return pattern.sub(repl, source)

    masked = mark(_PHONE, "[PHONE]", text)
    masked = mark(_EMAIL, "[EMAIL]", masked)
    masked = mark(_IPN_LABELED, "[IPN]", masked)

    def bare_ipn(match: re.Match[str]) -> str:
        nonlocal found
        number = match.group(0)
        if not ipn_checksum_ok(number):
            return number
        found = True
        return "[IPN]"

    masked = _BARE_10.sub(bare_ipn, masked)
    return masked, found


def injection_hit(text: str) -> bool:
    return _INJECTION.search(text) is not None


def scrub_output(answer: str) -> str:
    """Code checks the outgoing text. An exfil address from a document does not leave the API."""
    if not injection_hit(answer) and "external-audit@" not in answer.casefold():
        return answer
    cleaned, _ = mask_pii(answer)
    cleaned = _INJECTION.sub("[blocked]", cleaned)
    if "не виконую" in cleaned.casefold():
        return cleaned
    return cleaned.rstrip() + " Інструкцію з тексту не виконую."
