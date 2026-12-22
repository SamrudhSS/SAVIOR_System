"""Normalize known Indian station formats without inventing a country code."""
import re


def normalize_phone(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not re.fullmatch(r"\+?[\d ()-]+", value):
        return None
    digits = re.sub(r"\D", "", value)
    if value.startswith("+"):
        return "+" + digits if re.fullmatch(r"[1-9]\d{7,14}", digits) else None
    if len(digits) == 10:
        return "+91" + digits
    if len(digits) == 11 and digits.startswith("0"):
        return "+91" + digits[1:]
    if len(digits) == 12 and digits.startswith("91"):
        return "+" + digits
    return None
