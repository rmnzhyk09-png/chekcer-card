"""Сортировка записей по поставщикам данных.

Порядок приоритета:
1. Citi / Citibank
2. Experian
3. TransUnion
4. Equifax
5. Plaid
6. Chase
7. Amex
8. Остальные записи

Внутри одной группы сохраняется исходный порядок строк (стабильная
сортировка). Функция принимает строки таблицы (list/tuple ячеек), словари
или произвольные значения.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from is_citi_row import is_citi_row, iter_text

__all__ = [
    "PROVIDER_PATTERNS",
    "PROVIDER_PRIORITY",
    "NO_PROVIDER_RANK",
    "detect_providers",
    "is_citi_row",
    "provider_rank",
    "record_text",
    "sort_citi_data",
]

PROVIDER_PRIORITY: tuple[str, ...] = (
    "citi",
    "experian",
    "transunion",
    "equifax",
    "plaid",
    "chase",
    "amex",
)

PROVIDER_PATTERNS: dict[str, re.Pattern[str]] = {
    "citi": re.compile(
        r"(?<![A-Za-z0-9])citi(?:bank|group|cards?|customer)?(?![A-Za-z0-9])",
        re.IGNORECASE,
    ),
    "experian": re.compile(r"(?<![A-Za-z0-9])experian(?![A-Za-z0-9])", re.IGNORECASE),
    "transunion": re.compile(
        r"(?<![A-Za-z0-9])(?:transunion|trans\s+union)(?![A-Za-z0-9])",
        re.IGNORECASE,
    ),
    "equifax": re.compile(r"(?<![A-Za-z0-9])equifax(?![A-Za-z0-9])", re.IGNORECASE),
    "plaid": re.compile(r"(?<![A-Za-z0-9])plaid(?![A-Za-z0-9])", re.IGNORECASE),
    "chase": re.compile(
        r"(?<![A-Za-z0-9])(?:chase|jpmorgan(?:\s*chase)?|jp\s*morgan(?:\s*chase)?)(?![A-Za-z0-9])",
        re.IGNORECASE,
    ),
    "amex": re.compile(
        r"(?<![A-Za-z0-9])(?:amex|american\s+express)(?![A-Za-z0-9])",
        re.IGNORECASE,
    ),
}

_RANK = {key: index for index, key in enumerate(PROVIDER_PRIORITY)}
NO_PROVIDER_RANK = len(PROVIDER_PRIORITY)


def record_text(record: Any) -> str:
    """Собирает текст записи для поиска поставщиков."""
    return "\n".join(iter_text(record))


def detect_providers(record: Any) -> list[str]:
    """Возвращает ключи найденных поставщиков в порядке приоритета."""
    text = record_text(record)
    if not text:
        return []
    return [key for key in PROVIDER_PRIORITY if PROVIDER_PATTERNS[key].search(text)]


def provider_rank(record: Any) -> int:
    """Ранг записи для сортировки (0 — Citi, NO_PROVIDER_RANK — остальные)."""
    providers = detect_providers(record)
    if not providers:
        return NO_PROVIDER_RANK
    return min(_RANK[key] for key in providers)


def sort_citi_data(
    records: Iterable[Any],
    other_data: Any = None,
    card_data: Any = None,
    card_name: Any = None,
) -> list[Any]:
    """Сортирует записи по приоритету поставщика данных (стабильно).

    Дополнительные аргументы ``other_data``, ``card_data``, ``card_name``
    оставлены для обратной совместимости: если они переданы, их текст
    учитывается при определении поставщика.
    """
    if isinstance(records, (str, bytes, bytearray, Mapping)):
        items: list[Any] = [records]
    else:
        try:
            items = list(records)
        except TypeError:
            items = [records]

    extra = "\n".join(
        iter_text(other_data) + iter_text(card_data) + iter_text(card_name)
    )

    def key(item: Any) -> int:
        text = record_text(item)
        if extra:
            text = f"{text}\n{extra}"
        return provider_rank(text)

    return sorted(items, key=key)
