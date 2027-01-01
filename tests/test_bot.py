"""Тесты парсинга, фильтрации, поставщиков и сборки Telegram-приложения."""
from __future__ import annotations

import csv
import io
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import is_citi_row as citi_helpers  # noqa: E402
import sort_citi_data as sort_helpers  # noqa: E402
import telegram_bot as bot  # noqa: E402


SAMPLE_CSV = (
    "Citi_Card_Screening.csv\n"
    "Citi Customer Data\n"
    "Customer Name,Customer ID,Bank Type,Amount,Customer ID\n"
    "John Doe,12345, citibank,10000,12345\n"
    "Jane Smith,12346, citibank,5000,12346\n"
    "Bob Johnson,12347, citibank,15000,12347\n"
    "Alice Brown,12348, citibank,7500,12348\n"
    "Michael Davis,12349, citibank,20000,12349\n"
)

SOS_TXT = (
    "Citi Customer Data - sos1.txt test\n"
    "John Doe,12345, citibank,10000,12345\n"
    "Jane Smith,12346, citibank,5000,12346\n"
    "Bob Johnson,12347, citibank,15000,12347\n"
    "Alice Brown,12348, citibank,7500,12348\n"
    "Michael Davis,12349, citibank,20000,12349\n"
    "Test Customer,99999, anotherbank,5000,99999\n"
    "Another Customer,88888, anotherbank,10000,88888\n"
    "Citibank Customer,77777, citibank,30000,77777\n"
    "Citi Customer,66666, citibank,8000,66666\n"
    "Final Customer,55555, anotherbank,12000,55555\n"
)

MULTI_CSV = (
    "Name,Bank,Source\n"
    "John,Citibank,Experian\n"
    "Jane,Chase,TransUnion\n"
    "Bob,AMEX,Experian\n"
    "Alice,None,Plaid\n"
)


class TestParsing(unittest.TestCase):
    def test_is_citi_row(self):
        self.assertTrue(bot.is_citi_row(["John", "citibank"]))
        self.assertTrue(bot.is_citi_row(["Citi", "123"]))
        self.assertTrue(bot.is_citi_row(["CITIBANK"]))
        self.assertTrue(bot.is_citi_row(["Citi Double Cash"]))
        self.assertFalse(bot.is_citi_row(["Chase", "123"]))
        self.assertFalse(bot.is_citi_row(["citicorp"]))
        self.assertFalse(bot.is_citi_row(["mycitibank"]))

    def test_detect_providers(self):
        self.assertEqual(bot.detect_providers(["John", "Citibank", "Experian"]), ["citi", "experian"])
        self.assertEqual(
            bot.detect_providers(["Jane", "JPMorgan Chase", "TransUnion"]),
            ["chase", "transunion"],
        )
        self.assertEqual(bot.detect_providers(["Bob", "AMEX", "Equifax", "Plaid"]), ["amex", "equifax", "plaid"])
        self.assertEqual(bot.detect_providers(["Alice", "None"]), [])
        # Границы слова: не ловим municipal / citizenship / citicorp.
        self.assertEqual(bot.detect_providers(["municipal", "citizenship"]), [])

    def test_count_providers(self):
        parsed = bot.parse_file("multi.csv", MULTI_CSV.encode("utf-8"))
        counts = bot.count_providers(parsed)
        self.assertEqual(counts["citi"], 1)
        self.assertEqual(counts["chase"], 1)
        self.assertEqual(counts["amex"], 1)
        self.assertEqual(counts["experian"], 2)
        self.assertEqual(counts["transunion"], 1)
        self.assertEqual(counts["equifax"], 0)
        self.assertEqual(counts["plaid"], 1)

    def test_resolve_provider_key(self):
        self.assertEqual(bot.resolve_provider_key("1"), "citi")
        self.assertEqual(bot.resolve_provider_key("Citibank"), "citi")
        self.assertEqual(bot.resolve_provider_key("4"), "experian")
        self.assertEqual(bot.resolve_provider_key("trans union"), "transunion")
        self.assertIsNone(bot.resolve_provider_key("unknown"))

    def test_csv_with_preamble_and_duplicate_column(self):
        parsed = bot.parse_file("Citi_Card_Screening.csv", SAMPLE_CSV.encode("utf-8"))
        self.assertEqual(parsed.headers, [
            "Customer Name", "Customer ID", "Bank Type", "Amount", "Customer ID"
        ])
        self.assertEqual(parsed.total, 5)
        self.assertEqual(len(parsed.with_citi), 5)
        self.assertEqual(len(parsed.without_citi), 0)
        self.assertEqual(parsed.with_citi[0][0], "John Doe")

    def test_txt_without_header(self):
        parsed = bot.parse_file("sos1.txt", SOS_TXT.encode("utf-8"))
        self.assertEqual(parsed.headers, [f"Колонка {i}" for i in range(1, 6)])
        self.assertEqual(parsed.total, 10)
        self.assertEqual(len(parsed.with_citi), 7)
        self.assertEqual(len(parsed.without_citi), 3)
        self.assertEqual(parsed.without_citi[0][0], "Test Customer")

    def test_clean_csv_and_output_roundtrip(self):
        source = (
            "Index,Bank,CardType,Limit,Status\n"
            "0,Citibank,1234567890,50000,Active\n"
            "1,Citi,Royal,50000,Active\n"
            "2,Chase,Blue,40000,Active\n"
            "3,AMEX,Pink,75000,Active\n"
            "4,Citibank,Purple,60000,Active\n"
        )
        parsed = bot.parse_file("test_data.csv", source.encode("utf-8"))
        self.assertEqual(parsed.headers, ["Index", "Bank", "CardType", "Limit", "Status"])
        self.assertEqual(parsed.total, 5)
        self.assertEqual(len(parsed.with_citi), 3)
        self.assertEqual(len(parsed.without_citi), 2)

        raw = bot.rows_to_csv_bytes(parsed.headers, parsed.with_citi)
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
        self.assertEqual(rows[0], parsed.headers)
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[1][1], "Citibank")

    def test_cp1251_semicolon(self):
        raw = "Имя;Банк;Сумма\nИван;Citibank;100\nПётр;Сбербанк;200\n".encode("cp1251")
        parsed = bot.parse_file("clients.csv", raw)
        self.assertEqual(parsed.headers, ["Имя", "Банк", "Сумма"])
        self.assertEqual(parsed.total, 2)
        self.assertEqual(len(parsed.with_citi), 1)
        self.assertEqual(parsed.without_citi[0][0], "Пётр")

    def test_xlsx(self):
        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        ws.append(["Name", "Bank", "Amount"])
        ws.append(["John", "Citibank", 100])
        ws.append(["Jane", "Chase", 200])
        ws.append(["Bob", "Citi", 300])
        buffer = io.BytesIO()
        wb.save(buffer)

        parsed = bot.parse_file("clients.xlsx", buffer.getvalue())
        self.assertEqual(parsed.total, 3)
        self.assertEqual(len(parsed.with_citi), 2)
        self.assertEqual(len(parsed.without_citi), 1)

    def test_empty_and_bad_data(self):
        self.assertEqual(bot.parse_file("empty.csv", b"").total, 0)
        self.assertEqual(bot.parse_file("header.csv", b"Name,Bank\n").total, 0)
        with self.assertRaises(ValueError):
            bot.parse_file("binary.csv", b"\x00\x01\x02")
        with self.assertRaises(ValueError):
            bot.parse_file("image.png", b"data")

    def test_result_filenames_safe(self):
        citi, other = bot.result_filenames("../../Citi; DROP TABLE.csv")
        self.assertEqual(citi, "Citi_DROP_TABLE_citi.csv")
        self.assertEqual(other, "Citi_DROP_TABLE_without_citi.csv")
        self.assertEqual(bot.export_filename("../../Citi; DROP TABLE.csv", "citi"), "Citi_DROP_TABLE_citi.csv")

    def test_build_application_registers_handlers(self):
        app = bot.build_application("123456:TEST_TOKEN_FOR_UNIT_TEST")
        handlers = [h for group in app.handlers.values() for h in group]
        self.assertEqual(len(handlers), 9)
        self.assertIsNotNone(app.error_handlers)


class TestSupplierModules(unittest.TestCase):
    def test_is_citi_row_helper(self):
        self.assertTrue(citi_helpers.is_citi_row("John Doe", "Citibank Customer"))
        self.assertTrue(citi_helpers.is_citi_row("John Doe", {"name": "Citibank Customer"}))
        self.assertTrue(citi_helpers.is_citi_row("CitiBank Customer", {}))
        self.assertTrue(citi_helpers.is_citi_row("CitiCustomer", {"name": "CitiCustomer"}))
        self.assertTrue(citi_helpers.is_citi_row(["CitiCard", "123"]))
        self.assertFalse(citi_helpers.is_citi_row("Test Customer", {"name": "Test Customer"}))
        self.assertFalse(citi_helpers.is_citi_row("John Doe", {}))
        self.assertFalse(citi_helpers.is_citi_row(None, None))
        self.assertFalse(citi_helpers.is_citi_row("municipal", "citizenship"))

    def test_sort_citi_data_priority(self):
        records = [
            ["Other", "1"],
            ["Plaid", "2"],
            ["Equifax", "3"],
            ["TransUnion", "4"],
            ["Experian", "5"],
            ["Citibank", "6"],
            ["Chase", "7"],
            ["Amex", "8"],
            ["Other", "9"],
        ]
        ordered = sort_helpers.sort_citi_data(records)
        self.assertEqual(
            [row[0] for row in ordered],
            ["Citibank", "Experian", "TransUnion", "Equifax", "Plaid", "Chase", "Amex", "Other", "Other"],
        )
        # Стабильность внутри группы «остальные».
        self.assertEqual([row[1] for row in ordered if row[0] == "Other"], ["1", "9"])

    def test_sort_citi_data_accepts_dict_records(self):
        records = [
            {"name": "No bank", "card_data": {"name": "none"}},
            {"name": "Alice", "card_data": {"name": "Equifax"}},
            {"name": "Bob", "card_data": {"name": "Citibank Customer"}},
            {"name": "Carol", "card_data": {"name": "Experian"}},
        ]
        ordered = sort_helpers.sort_citi_data(records)
        self.assertEqual([item["name"] for item in ordered], ["Bob", "Carol", "Alice", "No bank"])

    def test_bot_exports_supplier_helpers(self):
        self.assertIs(bot.is_citi_row, citi_helpers.is_citi_row)
        self.assertIs(bot.sort_citi_data, sort_helpers.sort_citi_data)

    def test_parsed_rows_sorted_by_supplier(self):
        source = (
            "Name,Supplier\n"
            "No Supplier,None\n"
            "Plaid User,Plaid\n"
            "Equifax User,Equifax\n"
            "TransUnion User,TransUnion\n"
            "Experian User,Experian\n"
            "Citi User,Citibank\n"
        )
        parsed = bot.parse_file("suppliers.csv", source.encode("utf-8"))
        self.assertEqual(
            [row[1] for row in parsed.without_citi],
            ["Experian", "TransUnion", "Equifax", "Plaid", "None"],
        )
        self.assertEqual([row[1] for row in parsed.with_citi], ["Citibank"])
        self.assertEqual([row[1] for row in parsed.rows][0], "Citibank")


class _FakeFile:
    def __init__(self, data: bytes):
        self._data = data

    async def download_as_bytearray(self) -> bytearray:
        return bytearray(self._data)


class _FakeBot:
    def __init__(self, data: bytes):
        self._data = data

    async def get_file(self, file_id: str):
        return _FakeFile(self._data)


class _FakeStatusMessage:
    def __init__(self):
        self.edits: list[str] = []

    async def edit_text(self, text: str):
        self.edits.append(text)


class _FakeMessage:
    def __init__(self, document_name: str = "", document_data: bytes = b""):
        if document_name:
            self.document = type("Doc", (), {
                "file_name": document_name,
                "file_size": len(document_data),
                "file_id": "file-id",
            })()
        else:
            self.document = None
        self.replies: list[str] = []
        self.documents: list[tuple[str, str]] = []
        self.status_message = _FakeStatusMessage()

    async def reply_text(self, text: str):
        self.replies.append(text)
        return self.status_message

    async def reply_document(self, document, filename=None, caption=None):
        content = document.read()
        self.documents.append((filename or "", content.decode("utf-8-sig")))
        self.last_caption = caption
        return self.status_message


def _make_update(message: _FakeMessage, chat_id: int | None = None) -> object:
    attrs: dict[str, object] = {"effective_message": message}
    if chat_id is not None:
        attrs["effective_chat"] = type("Chat", (), {"id": chat_id})()
    return type("Update", (), attrs)()


class TestDocumentHandler(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.state_dir = tempfile.mkdtemp(prefix="citibank_test_state_")
        self._old_state_dir = os.environ.get("BOT_STATE_DIR")
        os.environ["BOT_STATE_DIR"] = self.state_dir

    def tearDown(self):
        if self._old_state_dir is None:
            os.environ.pop("BOT_STATE_DIR", None)
        else:
            os.environ["BOT_STATE_DIR"] = self._old_state_dir
        shutil.rmtree(self.state_dir, ignore_errors=True)

    async def test_document_is_processed_automatically(self):
        data = SAMPLE_CSV.encode("utf-8")
        message = _FakeMessage("clients.csv", data)
        update = _make_update(message)
        context = type("Context", (), {"bot": _FakeBot(data)})()
        await bot.document_message(update, context)
        self.assertEqual(len(message.documents), 2)
        names = [name for name, _ in message.documents]
        self.assertEqual(names, ["clients_citi.csv", "clients_without_citi.csv"])
        # В файле 5 строк, все с Citibank; второй файл содержит только заголовок.
        citi_rows = list(csv.reader(io.StringIO(message.documents[0][1])))
        other_rows = list(csv.reader(io.StringIO(message.documents[1][1])))
        self.assertEqual(len(citi_rows), 6)
        self.assertEqual(len(other_rows), 1)
        self.assertIn("Всего строк: 5", message.status_message.edits[-1])
        self.assertIn("Citi / Citibank: 5", message.status_message.edits[-1])

    async def test_bad_extension_is_rejected(self):
        data = b"not a table"
        message = _FakeMessage("photo.png", data)
        update = _make_update(message)
        context = type("Context", (), {"bot": _FakeBot(data)})()
        await bot.document_message(update, context)
        self.assertEqual(message.documents, [])
        self.assertIn("Поддерживаются CSV", message.replies[0])

    async def test_summary_and_export_after_upload(self):
        data = MULTI_CSV.encode("utf-8")
        message = _FakeMessage("clients.csv", data)
        update = _make_update(message, chat_id=555)
        context = type("Context", (), {"bot": _FakeBot(data)})()
        await bot.document_message(update, context)

        summary_message = _FakeMessage()
        await bot.summary_command(_make_update(summary_message, chat_id=555), context)
        self.assertIn("Всего строк: 4", summary_message.replies[-1])
        self.assertIn("Experian: 2", summary_message.replies[-1])
        self.assertIn("Citi / Citibank: 1", summary_message.replies[-1])

        export_message = _FakeMessage()
        export_context = type("Context", (), {"args": ["4"], "bot": _FakeBot(data)})()
        await bot.export_command(_make_update(export_message, chat_id=555), export_context)
        self.assertEqual(len(export_message.documents), 1)
        name, content = export_message.documents[0]
        self.assertEqual(name, "clients_experian.csv")
        rows = list(csv.reader(io.StringIO(content)))
        self.assertEqual(rows[0], ["Name", "Bank", "Source"])
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[1][0], "John")
        self.assertEqual(rows[2][0], "Bob")

    async def test_summary_without_upload(self):
        message = _FakeMessage()
        context = type("Context", (), {})()
        await bot.summary_command(_make_update(message, chat_id=999), context)
        self.assertIn("Пока нет статистики", message.replies[-1])

        export_message = _FakeMessage()
        export_context = type("Context", (), {"args": ["citi"]})()
        await bot.export_command(_make_update(export_message, chat_id=999), export_context)
        self.assertIn("Сначала отправьте", export_message.replies[-1])


if __name__ == "__main__":
    unittest.main(verbosity=2)
