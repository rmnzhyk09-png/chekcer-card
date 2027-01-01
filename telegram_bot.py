"""Telegram-бот для сортировки клиентских данных по банкам Citibank/Citi.

Бот принимает CSV, TXT/TSV или XLSX-файл (до 20 МБ), автоматически делит
строки на две группы — с упоминанием Citibank/Citi и без него — и отправляет
пользователю два CSV-файла. Данные обрабатываются в памяти/во временной папке
и не сохраняются на сервере.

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
CITI_PATTERN = re.compile(r"(?<![A-Za-z0-9])(?:citibank|citi)(?![A-Za-z0-9])", re.IGNORECASE)
NUMERIC_RE = re.compile(r"[-+]?\d+(?:[.,]\d+)?")
ALPHA_RE = re.compile(r"[A-Za-zА-Яа-яЁё]")

_STATS: dict[str, int] = {"processed_files": 0, "total_rows": 0, "citi_rows": 0}
_BOT_USERNAME = ""


@dataclass
class ParsedData:
    headers: list[str]
    with_citi: list[list[str]]
    without_citi: list[list[str]]

    @property
    def total(self) -> int:
        return len(self.with_citi) + len(self.without_citi)


def is_citi_row(row: Sequence[str]) -> bool:
    """True, если хотя бы в одной ячейке строки есть Citibank или Citi."""
    return any(CITI_PATTERN.search(str(value)) for value in row if value)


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
        return ParsedData([], [], [])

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
    return ParsedData(headers, with_citi, without_citi)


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


def result_filenames(filename: str) -> tuple[str, str]:
    stem = Path(filename or "data").stem
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-") or "data"
    stem = stem[:60]
    return f"{stem}_citi.csv", f"{stem}_without_citi.csv"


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
    "Пришлите CSV, TXT или XLSX-файл со списком клиентов документом — я сразу "
    "разделю строки на две группы:\n"
    "• с Citibank/Citi\n"
    "• без Citibank/Citi\n\n"
    "В ответ придут два CSV-файла с исходными колонками.\n"
    "Поддерживаются CSV, TXT/TSV и XLSX. Максимальный размер файла — 20 МБ."
)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "Привет! Я бот для сортировки клиентских данных по банкам.\n\n" + HELP_TEXT
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(HELP_TEXT)


async def upload_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "Просто отправьте CSV, TXT или XLSX-файл документом в этот чат — "
        "обработка начнётся автоматически."
    )


async def process_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "Файл обрабатывается автоматически сразу после отправки: пришлите "
        "CSV, TXT или XLSX-документ, и я верну два готовых CSV."
    )


async def text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None:
        return
    await message.reply_text(
        "Я работаю с файлами. Пришлите CSV, TXT или XLSX-документ — "
        "и я автоматически разделю данные по Citibank/Citi."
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
        await status_message.edit_text(
            f"Готово! Всего строк: {parsed.total}; "
            f"с Citibank/Citi: {len(parsed.with_citi)}; "
            f"без Citibank/Citi: {len(parsed.without_citi)}."
        )
        logger.info(
            "Обработан файл %r: всего=%s, citi=%s, other=%s",
            filename,
            parsed.total,
            len(parsed.with_citi),
            len(parsed.without_citi),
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
                BotCommand("help", "Как обрабатывать файлы"),
                BotCommand("upload", "Как загрузить файл"),
                BotCommand("process", "Обработка файла"),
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
