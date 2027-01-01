"""Telegram-бот для сортировки клиентских данных по банкам и поставщикам услуг.

Бот принимает CSV, TXT/TSV или XLSX-файл (до 20 МБ), автоматически:
- делит строки на две группы — с упоминанием Citibank/Citi и без него;
- присылает пользователю два CSV-файла с исходными колонками;
- определяет упоминания эмитентов и поставщиков услуг: Citi/Citibank, Chase,
  Amex, Experian, TransUnion, Equifax, Plaid;
- хранит последний загруженный файл в состоянии чата (во временной папке),
  чтобы работали команды /summary и /export для выбранного поставщика.

Запуск:
    TELEGRAM_TOKEN=... python telegram_bot.py

На Render токен берётся из переменной окружения TELEGRAM_TOKEN (или
TELEGRAM_BOT_TOKEN), порт health-check — из PORT.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Sequence
from urllib.parse import urlsplit

from telegram import BotCommand, Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("citibank_bot")
# httpx на уровне INFO логирует полный URL запроса, включая токен бота.
# Скрываем эти логи, чтобы токен не попадал в лог Render.
for _noisy_logger in ("httpx", "httpcore"):
    logging.getLogger(_noisy_logger).setLevel(logging.WARNING)

MAX_FILE_BYTES = 20 * 1024 * 1024  # ограничение Bot API на скачивание файла
SUPPORTED_EXTENSIONS = {".csv", ".txt", ".tsv", ".xlsx"}
NUMERIC_RE = re.compile(r"[-+]?\d+(?:[.,]\d+)?")
ALPHA_RE = re.compile(r"[A-Za-zА-Яа-яЁё]")

# Эмитенты и поставщики услуг. Границы слова не дают ложных срабатываний
# вроде "municipal" / "recital" / "citicorp".
PROVIDER_SPECS: list[tuple[str, str, re.Pattern[str]]] = [
    (
        "citi",
        "Citi / Citibank",
        re.compile(r"(?<![A-Za-z0-9])citi(?:bank|group|cards?)?(?![A-Za-z0-9])", re.IGNORECASE),
    ),
    (
        "chase",
        "Chase",
        re.compile(
            r"(?<![A-Za-z0-9])(?:chase|jpmorgan(?:\s*chase)?|jp\s*morgan(?:\s*chase)?)(?![A-Za-z0-9])",
            re.IGNORECASE,
        ),
    ),
    (
        "amex",
        "Amex",
        re.compile(r"(?<![A-Za-z0-9])(?:amex|american\s+express)(?![A-Za-z0-9])", re.IGNORECASE),
    ),
    (
        "experian",
        "Experian",
        re.compile(r"(?<![A-Za-z0-9])experian(?![A-Za-z0-9])", re.IGNORECASE),
    ),
    (
        "transunion",
        "TransUnion",
        re.compile(r"(?<![A-Za-z0-9])(?:transunion|trans\s+union)(?![A-Za-z0-9])", re.IGNORECASE),
    ),
    (
        "equifax",
        "Equifax",
        re.compile(r"(?<![A-Za-z0-9])equifax(?![A-Za-z0-9])", re.IGNORECASE),
    ),
    (
        "plaid",
        "Plaid",
        re.compile(r"(?<![A-Za-z0-9])plaid(?![A-Za-z0-9])", re.IGNORECASE),
    ),
]
_PROVIDER_DISPLAY = {key: display for key, display, _ in PROVIDER_SPECS}
_PROVIDER_PATTERNS = {key: pattern for key, _, pattern in PROVIDER_SPECS}
_CITI_PATTERN = _PROVIDER_PATTERNS["citi"]

EXPORT_ALIASES: dict[str, str] = {
    "1": "citi",
    "citi": "citi",
    "citibank": "citi",
    "citi/citibank": "citi",
    "citi / citibank": "citi",
    "2": "chase",
    "chase": "chase",
    "jpmorgan": "chase",
    "jp morgan": "chase",
    "3": "amex",
    "amex": "amex",
    "american express": "amex",
    "4": "experian",
    "experian": "experian",
    "5": "transunion",
    "transunion": "transunion",
    "trans union": "transunion",
    "6": "equifax",
    "equifax": "equifax",
    "7": "plaid",
    "plaid": "plaid",
}

_STATS: dict[str, int] = {"processed_files": 0, "total_rows": 0, "citi_rows": 0}
_BOT_USERNAME = ""
_STATE_LOCK = threading.Lock()
_STATE_MAX_AGE_SECONDS = 24 * 60 * 60


@dataclass
class ParsedData:
    headers: list[str]
    rows: list[list[str]]
    with_citi: list[list[str]]
    without_citi: list[list[str]]

    @property
    def total(self) -> int:
        return len(self.rows)


def _row_text(row: Sequence[str]) -> str:
    return "\n".join(str(value) for value in row if value)


def detect_providers(row: Sequence[str]) -> list[str]:
    """Возвращает ключи эмитентов/поставщиков, упомянутых в строке."""
    text = _row_text(row)
    if not text:
        return []
    return [key for key, _, pattern in PROVIDER_SPECS if pattern.search(text)]


def is_citi_row(row: Sequence[str]) -> bool:
    """True, если хотя бы в одной ячейке строки есть Citibank/Citi."""
    return any(_CITI_PATTERN.search(str(value)) for value in row if value)


def row_matches_provider(row: Sequence[str], key: str) -> bool:
    pattern = _PROVIDER_PATTERNS[key]
    return bool(pattern.search(_row_text(row)))


def count_providers(parsed: ParsedData) -> dict[str, int]:
    counts = {key: 0 for key, _, _ in PROVIDER_SPECS}
    for row in parsed.rows:
        for key in detect_providers(row):
            counts[key] += 1
    return counts


def _looks_like_header(row: Sequence[str]) -> bool:
    cells = [str(c).strip() for c in row if str(c).strip()]
    if len(cells) < 2:
        return False
    # В строке данных обычно есть числовые значения (ID, сумма, счёт).
    if any(NUMERIC_RE.fullmatch(cell) for cell in cells):
        return False
    return sum(1 for cell in cells if ALPHA_RE.search(cell)) >= 2


def _clean_rows(rows: Sequence[Sequence[object]]) -> list[list[str]]:
    cleaned: list[list[str]] = []
    for row in rows:
        cells = ["" if value is None else str(value).strip() for value in row]
        while cells and cells[-1] == "":
            cells.pop()
        if any(cells):
            cleaned.append(cells)
    return cleaned


def split_records(rows: Sequence[Sequence[object]]) -> ParsedData:
    """Определяет заголовок, убирает служебные строки и делит данные на группы."""
    cleaned = _clean_rows(rows)
    if not cleaned:
        return ParsedData([], [], [], [])

    header_index: int | None = None
    headers: list[str] | None = None

    # Ищем первую «табличную» строку; строки-заголовки-одиночки (название файла,
    # название отчёта) пропускаются.
    for idx, row in enumerate(cleaned[:10]):
        if len(row) >= 2:
            if _looks_like_header(row):
                header_index = idx
                headers = row
            break

    if headers is None:
        width = max(len(row) for row in cleaned)
        headers = [f"Колонка {i + 1}" for i in range(width)]
        data_rows = cleaned
    else:
        data_rows = cleaned[header_index + 1 :]  # type: ignore[operator]

    width = max([len(headers)] + [len(row) for row in data_rows])
    if len(headers) < width:
        headers = headers + [f"Колонка {i + 1}" for i in range(len(headers), width)]

    normalized: list[list[str]] = []
    for row in data_rows:
        if len(row) == 1 and width > 1:
            # Служебная строка/примечание, а не запись таблицы.
            continue
        if len(row) < width:
            row = row + [""] * (width - len(row))
        normalized.append(row)

    with_citi = [row for row in normalized if is_citi_row(row)]
    without_citi = [row for row in normalized if not is_citi_row(row)]
    return ParsedData(headers, normalized, with_citi, without_citi)


def _decode_text(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "cp1251", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _detect_delimiter(text: str) -> str:
    sample = "\n".join(text.splitlines()[:25])
    try:
        return csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
    except csv.Error:
        counts = {delimiter: sample.count(delimiter) for delimiter in ",;\t|"}
        best = max(counts, key=counts.get)
        return best if counts[best] else ","


def _parse_csv(data: bytes) -> list[list[str]]:
    if b"\x00" in data[:4096]:
        raise ValueError("Файл не похож на текстовый CSV/TXT")
    text = _decode_text(data)
    delimiter = _detect_delimiter(text)
    return [list(row) for row in csv.reader(io.StringIO(text), delimiter=delimiter)]


def _parse_xlsx(data: bytes) -> list[list[str]]:
    from openpyxl import load_workbook

    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        sheet = workbook.active
        rows: list[list[str]] = []
        for values in sheet.iter_rows(values_only=True):
            rows.append(["" if value is None else str(value).strip() for value in values])
        return rows
    finally:
        workbook.close()


def parse_file(filename: str, data: bytes) -> ParsedData:
    """Парсит CSV/TXT/TSV/XLSX из байтов и возвращает разбиение по Citibank/Citi."""
    extension = Path(filename or "").suffix.lower()
    if extension == ".xlsx":
        rows = _parse_xlsx(data)
    elif extension in {".csv", ".txt", ".tsv"}:
        rows = _parse_csv(data)
    else:
        raise ValueError(f"Неподдерживаемый формат файла: {extension or 'без расширения'}")
    return split_records(rows)


def rows_to_csv_bytes(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(headers)
    writer.writerows(rows)
    # BOM помогает Excel корректно открыть кириллицу.
    return buffer.getvalue().encode("utf-8-sig")


def _safe_stem(filename: str) -> str:
    stem = Path(filename or "data").stem
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-") or "data"
    return stem[:60]


def result_filenames(filename: str) -> tuple[str, str]:
    stem = _safe_stem(filename)
    return f"{stem}_citi.csv", f"{stem}_without_citi.csv"


def export_filename(filename: str, provider_key: str) -> str:
    return f"{_safe_stem(filename)}_{provider_key}.csv"


def resolve_provider_key(raw: str) -> str | None:
    text = " ".join(str(raw).strip().lower().split())
    if text in EXPORT_ALIASES:
        return EXPORT_ALIASES[text]
    for key, display, _ in PROVIDER_SPECS:
        if text in (key, display.lower()):
            return key
    return None


# ---------------------------------------------------------------------------
# Состояние последнего загруженного файла (для /summary и /export)
# ---------------------------------------------------------------------------


def _state_dir() -> Path:
    custom = os.environ.get("BOT_STATE_DIR", "").strip()
    base = Path(custom) if custom else Path(tempfile.gettempdir()) / "citibank_bot_state"
    base.mkdir(parents=True, exist_ok=True)
    return base


def _cleanup_state(base: Path) -> None:
    now = time.time()
    try:
        for path in base.iterdir():
            if path.is_file() and now - path.stat().st_mtime > _STATE_MAX_AGE_SECONDS:
                path.unlink(missing_ok=True)
    except OSError:
        pass


def _save_last_upload(
    chat_id: int,
    filename: str,
    data: bytes,
    counts: dict[str, int],
    total: int,
) -> None:
    with _STATE_LOCK:
        base = _state_dir()
        _cleanup_state(base)
        (base / f"{int(chat_id)}.bin").write_bytes(data)
        meta = {
            "filename": filename,
            "total": total,
            "provider_counts": counts,
            "updated_at": int(time.time()),
        }
        (base / f"{int(chat_id)}.json").write_text(
            json.dumps(meta, ensure_ascii=False), encoding="utf-8"
        )


def _load_last_upload(chat_id: int) -> tuple[dict, bytes] | None:
    with _STATE_LOCK:
        base = _state_dir()
        meta_path = base / f"{int(chat_id)}.json"
        data_path = base / f"{int(chat_id)}.bin"
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            data = data_path.read_bytes()
        except (OSError, ValueError):
            return None
        if not isinstance(meta, dict):
            return None
        return meta, data


def _get_chat_id(update: object) -> int | None:
    chat = getattr(update, "effective_chat", None)
    if chat is not None:
        chat_id = getattr(chat, "id", None)
        if chat_id is not None:
            return int(chat_id)
    message = getattr(update, "effective_message", None) or getattr(update, "message", None)
    chat_id = getattr(message, "chat_id", None)
    if chat_id is None:
        chat = getattr(message, "chat", None)
        chat_id = getattr(chat, "id", None)
    return int(chat_id) if chat_id is not None else None


# ---------------------------------------------------------------------------
# HTTP health-check для Render и keep-alive пингов
# ---------------------------------------------------------------------------


class _HealthHandler(BaseHTTPRequestHandler):
    server_version = "CitiBotHealth/1.0"

    def _handle(self, send_body: bool) -> None:
        path = urlsplit(self.path).path
        if path in ("/", "/health", "/healthz"):
            status = 200
            payload = json.dumps(
                {
                    "status": "ok",
                    "bot": _BOT_USERNAME,
                    **_STATS,
                },
                ensure_ascii=False,
            ).encode("utf-8")
            content_type = "application/json; charset=utf-8"
        else:
            status = 404
            payload = b'{"status":"not_found"}'
            content_type = "application/json; charset=utf-8"

        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if send_body:
            self.wfile.write(payload)
        logger.info(
            "HTTP %s %s -> %s peer=%s xff=%s ua=%r",
            self.command,
            self.path,
            status,
            self.client_address[0],
            self.headers.get("X-Forwarded-For", "-"),
            self.headers.get("User-Agent", "-"),
        )

    def do_GET(self) -> None:  # noqa: N802
        self._handle(True)

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle(False)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        # Отключаем стандартный лог, чтобы не дублировать запросы.
        return


def _start_health_server() -> ThreadingHTTPServer | None:
    raw_port = os.environ.get("PORT", "").strip()
    if not raw_port:
        return None
    try:
        port = int(raw_port)
        if port <= 0:
            return None
        server = ThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
    except (ValueError, OSError):
        logger.exception("Не удалось запустить HTTP health-check на PORT=%s", raw_port)
        return None
    thread = threading.Thread(target=server.serve_forever, name="health-http", daemon=True)
    thread.start()
    logger.info("HTTP health-check слушает 0.0.0.0:%s (GET /health)", port)
    return server


# ---------------------------------------------------------------------------
# Telegram handlers
# ---------------------------------------------------------------------------

HELP_TEXT = (
    "Пришлите CSV, TXT/TSV или XLSX-файл документом — я сразу обработаю его:\n"
    "• разделю строки на две группы: с Citibank/Citi и без него;\n"
    "• пришлю два CSV-файла с исходными колонками;\n"
    "• посчитаю упоминания эмитентов и поставщиков услуг: Citi/Citibank, "
    "Chase, Amex, Experian, TransUnion, Equifax, Plaid.\n\n"
    "Команды:\n"
    "/issuer_check — список проверяемых эмитентов и поставщиков\n"
    "/summary — статистика по последнему загруженному файлу\n"
    "/export citi — выгрузить строки по эмитенту/поставщику "
    "(можно номером: /export 1)\n\n"
    "Максимальный размер файла — 20 МБ."
)


def _providers_menu() -> str:
    return "\n".join(
        f"{i}. {display}" for i, (_, display, _) in enumerate(PROVIDER_SPECS, start=1)
    )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "Привет! Я бот для сортировки клиентских данных по банкам и поставщикам услуг.\n\n"
        + HELP_TEXT
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(HELP_TEXT)


async def upload_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "Просто отправьте CSV, TXT/TSV или XLSX-файл документом в этот чат — "
        "обработка начнётся автоматически."
    )


async def process_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "Файл обрабатывается автоматически сразу после отправки: пришлите "
        "CSV, TXT или XLSX-документ, и я верну два готовых CSV."
    )


async def issuer_check_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "Проверка по эмитентам и поставщикам услуг:\n"
        + _providers_menu()
        + "\n\nОтправьте CSV/TXT/XLSX-файл — я автоматически проверю строки "
        "по всем этим поставщикам. Для выгрузки по одному используйте "
        "/export citi (или другой номер/название)."
    )


async def summary_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None:
        return
    chat_id = _get_chat_id(update)
    stored = _load_last_upload(chat_id) if chat_id is not None else None
    if stored is None:
        await message.reply_text(
            "Пока нет статистики — отправьте CSV/TXT/XLSX-файл, "
            "и я посчитаю строки по каждому поставщику."
        )
        return
    meta, _ = stored
    counts = meta.get("provider_counts")
    if not isinstance(counts, dict):
        counts = {}
    total = meta.get("total", 0)
    lines = [
        f"Последний файл: {meta.get('filename', '—')}",
        f"Всего строк: {total}",
        "",
        "Упоминания эмитентов и поставщиков услуг:",
    ]
    for key, display, _ in PROVIDER_SPECS:
        lines.append(f"{display}: {counts.get(key, 0)}")
    await message.reply_text("\n".join(lines))


async def export_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None:
        return
    raw = " ".join(getattr(context, "args", None) or []).strip()
    if not raw:
        await message.reply_text(
            "Выберите эмитента/поставщика для отбора строк:\n"
            + _providers_menu()
            + "\n\nОтправьте: /export citi или /export 1"
        )
        return

    key = resolve_provider_key(raw)
    if key is None:
        await message.reply_text(
            "Неизвестный эмитент/поставщик. Варианты: citi, chase, amex, "
            "experian, transunion, equifax, plaid (или номер 1–7)."
        )
        return

    chat_id = _get_chat_id(update)
    stored = _load_last_upload(chat_id) if chat_id is not None else None
    if stored is None:
        await message.reply_text(
            "Сначала отправьте CSV/TXT/XLSX-файл — после этого заработает /export."
        )
        return

    meta, data = stored
    stored_name = str(meta.get("filename") or "upload")
    try:
        parsed = parse_file(stored_name, data)
    except Exception:
        logger.exception("Ошибка повторного парсинга файла %r для /export", stored_name)
        await message.reply_text(
            "Не удалось повторно обработать последний файл. Отправьте его снова."
        )
        return

    matched = [row for row in parsed.rows if row_matches_provider(row, key)]
    name = export_filename(stored_name, key)
    content = rows_to_csv_bytes(parsed.headers, matched)
    display = _PROVIDER_DISPLAY[key]
    try:
        with tempfile.TemporaryDirectory(prefix="citibank_export_") as tmpdir:
            path = Path(tmpdir) / name
            path.write_bytes(content)
            with path.open("rb") as file_obj:
                await message.reply_document(
                    document=file_obj,
                    filename=name,
                    caption=f"{display}: {len(matched)} строк(и)",
                )
    except Exception:
        logger.exception("Ошибка отправки экспорта для %r", stored_name)
        await message.reply_text("Не удалось отправить файл экспорта. Попробуйте ещё раз.")


async def text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None:
        return
    await message.reply_text(
        "Я работаю с файлами. Пришлите CSV, TXT/TSV или XLSX-документ — "
        "и я автоматически разделю данные по Citibank/Citi и посчитаю поставщиков.\n"
        "Команды: /summary — статистика, /export citi — выгрузка по поставщику."
    )


async def document_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    document = message.document if message else None
    if message is None or document is None:
        return

    filename = document.file_name or "upload"
    extension = Path(filename).suffix.lower()
    if extension not in SUPPORTED_EXTENSIONS:
        await message.reply_text(
            "Поддерживаются CSV, TXT/TSV и XLSX. "
            "Пересохраните файл в один из этих форматов и отправьте снова."
        )
        return
    if document.file_size and document.file_size > MAX_FILE_BYTES:
        await message.reply_text(
            "Файл больше 20 МБ — Telegram не даст боту скачать его. "
            "Разделите файл на части поменьше."
        )
        return

    status_message = await message.reply_text("Файл получен, обрабатываю…")
    try:
        tg_file = await context.bot.get_file(document.file_id)
        data = bytes(await tg_file.download_as_bytearray())
        if len(data) > MAX_FILE_BYTES:
            await status_message.edit_text("Файл больше 20 МБ — уменьшите его и отправьте снова.")
            return

        parsed = parse_file(filename, data)
        if not parsed.total:
            await status_message.edit_text(
                "В файле не нашлось строк с данными. Проверьте, что это таблица CSV/TXT/XLSX "
                "с заголовком и хотя бы одной строкой."
            )
            return

        counts = count_providers(parsed)
        citi_name, other_name = result_filenames(filename)
        citi_bytes = rows_to_csv_bytes(parsed.headers, parsed.with_citi)
        other_bytes = rows_to_csv_bytes(parsed.headers, parsed.without_citi)

        with tempfile.TemporaryDirectory(prefix="citibank_bot_") as tmpdir:
            citi_path = Path(tmpdir) / citi_name
            other_path = Path(tmpdir) / other_name
            citi_path.write_bytes(citi_bytes)
            other_path.write_bytes(other_bytes)

            with citi_path.open("rb") as citi_file:
                await message.reply_document(
                    document=citi_file,
                    filename=citi_name,
                    caption=f"С Citibank/Citi: {len(parsed.with_citi)} строк(и)",
                )
            with other_path.open("rb") as other_file:
                await message.reply_document(
                    document=other_file,
                    filename=other_name,
                    caption=f"Без Citibank/Citi: {len(parsed.without_citi)} строк(и)",
                )

        _STATS["processed_files"] += 1
        _STATS["total_rows"] += parsed.total
        _STATS["citi_rows"] += len(parsed.with_citi)

        chat_id = _get_chat_id(update)
        if chat_id is not None:
            try:
                _save_last_upload(chat_id, filename, data, counts, parsed.total)
            except Exception:
                logger.warning("Не удалось сохранить последний файл для чата %s", chat_id, exc_info=True)

        providers_line = ", ".join(
            f"{display}: {counts[key]}" for key, display, _ in PROVIDER_SPECS
        )
        await status_message.edit_text(
            f"Готово! Всего строк: {parsed.total}; "
            f"с Citibank/Citi: {len(parsed.with_citi)}; "
            f"без Citibank/Citi: {len(parsed.without_citi)}.\n"
            f"Поставщики: {providers_line}"
        )
        logger.info(
            "Обработан файл %r: всего=%s, citi=%s, other=%s, providers=%s",
            filename,
            parsed.total,
            len(parsed.with_citi),
            len(parsed.without_citi),
            {key: counts[key] for key, _, _ in PROVIDER_SPECS if counts[key]},
        )
    except Exception:
        logger.exception("Ошибка обработки файла %r", filename)
        try:
            await status_message.edit_text(
                "Не удалось обработать файл. Проверьте, что это корректный CSV/TXT/XLSX "
                "и попробуйте снова."
            )
        except Exception:
            logger.exception("Не удалось отправить сообщение об ошибке")


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Ошибка при обработке обновления", exc_info=context.error)
    if isinstance(update, Update) and update.effective_message is not None:
        try:
            await update.effective_message.reply_text(
                "Произошла ошибка при обработке запроса. Попробуйте ещё раз."
            )
        except Exception:
            logger.exception("Не удалось сообщить пользователю об ошибке")


async def _post_init(application: Application) -> None:
    global _BOT_USERNAME
    me = await application.bot.get_me()
    _BOT_USERNAME = me.username or ""
    logger.info("Бот @%s (id=%s) запущен и слушает Telegram", me.username, me.id)
    try:
        await application.bot.set_my_commands(
            [
                BotCommand("start", "Запустить бота"),
                BotCommand("help", "Справка"),
                BotCommand("upload", "Как загрузить файл"),
                BotCommand("process", "Обработка файла"),
                BotCommand("issuer_check", "Эмитенты и поставщики услуг"),
                BotCommand("summary", "Статистика по последнему файлу"),
                BotCommand("export", "Экспорт строк по поставщику"),
            ]
        )
    except Exception:
        logger.warning("Не удалось обновить список команд", exc_info=True)


def build_application(token: str) -> Application:
    application = Application.builder().token(token).post_init(_post_init).build()
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("upload", upload_command))
    application.add_handler(CommandHandler("process", process_command))
    application.add_handler(CommandHandler("issuer_check", issuer_check_command))
    application.add_handler(CommandHandler("summary", summary_command))
    application.add_handler(CommandHandler("export", export_command))
    application.add_handler(MessageHandler(filters.Document.ALL, document_message))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_message))
    application.add_error_handler(error_handler)
    return application


def get_token() -> str:
    token = (
        os.environ.get("TELEGRAM_BOT_TOKEN")
        or os.environ.get("TELEGRAM_TOKEN")
        or ""
    ).strip()
    if not token or token.startswith("YOUR_") or ":" not in token:
        raise SystemExit(
            "Не задан корректный токен бота. Укажите TELEGRAM_TOKEN "
            "(или TELEGRAM_BOT_TOKEN) в переменных окружения."
        )
    return token


def main() -> None:
    token = get_token()
    server = _start_health_server()
    try:
        application = build_application(token)
        logger.info("Запуск Telegram-бота (long polling)…")
        application.run_polling()
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    main()
