"""Проверка наличия Citi/Citibank в записи.

Функция ``is_citi_row(name, card_data)`` понимает:
- ``name`` — строку, список/кортеж ячеек таблицы или другое значение;
- ``card_data`` — словарь с полями записи, строку или последовательность
  (необязательный аргумент).

Ключевые слова: CitiBank, CitiCard, Citibank, Citi, Citibank Customer,
Citi Customer, CitiCustomer. Границы слова не дают ложных срабатываний
вроде ``municipal``, ``recital`` или ``citicorp``.
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

CITI_KEYWORDS = (
    "citibank",
    "citicard",
    "citigroup",
    "citi",
    "citibank customer",
    "citi customer",
    "citicustomer",
)

CITI_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])citi(?:bank|group|cards?|customer)?(?![A-Za-z0-9])",
    re.IGNORECASE,
)


def iter_text(value: Any) -> list[str]:
    """Рекурсивно собирает строковые значения из строк, словарей и списков."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (bytes, bytearray)):
        return [bytes(value).decode("utf-8", errors="replace")]
    if isinstance(value, Mapping):
        parts: list[str] = []
        for item in value.values():
            parts.extend(iter_text(item))
        return parts
    if isinstance(value, Sequence):
        parts = []
        for item in value:
            parts.extend(iter_text(item))
        return parts
    return [str(value)]


def is_citi_row(name: Any, card_data: Any = None) -> bool:
    """Возвращает True, если в ``name`` или ``card_data`` есть Citi/Citibank."""
    text = "\n".join(iter_text(name) + iter_text(card_data))
    if not text.strip():
        return False
    return bool(CITI_PATTERN.search(text))
