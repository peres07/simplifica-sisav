import io
import re
import unittest
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock

from openpyxl import load_workbook
from telegram.ext import CallbackQueryHandler

from bot.exports import (
    QueryExports,
    _pdf_text,
    render_csv,
    render_pdf,
    render_xlsx,
)


def _token(markup) -> str:
    return markup.inline_keyboard[0][0].callback_data.split(":", 1)[1]


def _update(user_id: int, data: str, chat_type: str = "private"):
    query = SimpleNamespace(
        data=data,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(chat_id=1000),
    )
    return SimpleNamespace(
        callback_query=query,
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=1000, type=chat_type),
    )


def _context():
    return SimpleNamespace(
        bot=SimpleNamespace(send_message=AsyncMock(), send_document=AsyncMock())
    )


class RenderTests(TestCase):
    def test_pdf_keeps_accents_and_splits_long_tables(self):
        rows = tuple((f"Disciplina {i}", str(i)) for i in range(250))
        pdf = render_pdf("Notas", (("Disciplina", "Nota"), ("Cálculo", "10")) + rows)

        self.assertTrue(pdf.startswith(b"%PDF-"))
        self.assertGreaterEqual(len(re.findall(rb"/Type\s*/Page(?!s)", pdf)), 2)
        media_box = re.search(rb"/MediaBox\s*\[\s*0\s+0\s+([\d.]+)\s+([\d.]+)\s*\]", pdf)
        self.assertIsNotNone(media_box)
        self.assertGreater(float(media_box.group(1)), float(media_box.group(2)))
        self.assertEqual(_pdf_text("Cálculo, ação, coração"), "Cálculo, ação, coração")
        self.assertEqual(_pdf_text("Ca\u0301lculo"), "Cálculo")
        self.assertNotIn("📚", _pdf_text("Cálculo 📚"))

    def test_xlsx_is_readable_and_formula_safe(self):
        content = render_xlsx("Notas 2026", (
            ("Disciplina", "Nota"),
            ("=SUM(A1:A2)", "@cmd"),
            ("  =1+1", "Cálculo"),
            ("\n=1+1", "Nova linha"),
        ))
        sheet = load_workbook(io.BytesIO(content)).active

        self.assertEqual(sheet.title, "Notas 2026")
        self.assertEqual(sheet["A1"].value, "Disciplina")
        self.assertTrue(sheet["A1"].font.bold)
        self.assertEqual(sheet["A2"].value, "'=SUM(A1:A2)")
        self.assertEqual(sheet["A2"].data_type, "s")
        self.assertEqual(sheet["A3"].value, "'  =1+1")
        self.assertEqual(sheet["A3"].data_type, "s")
        self.assertEqual(sheet["A4"].value, "'\n=1+1")
        self.assertEqual(sheet["A4"].data_type, "s")
        self.assertEqual(sheet["B3"].value, "Cálculo")
        self.assertEqual(sheet.freeze_panes, "A2")
        self.assertGreater(sheet.column_dimensions["A"].width, 8)

    def test_xlsx_accepts_ragged_rows(self):
        sheet = load_workbook(io.BytesIO(render_xlsx("Faltas", (
            ("Disciplina", "Faltas", "Limite"),
            ("Cálculo", "3"),
        )))).active

        self.assertIsNone(sheet["C2"].value)
        self.assertEqual(sheet.max_column, 3)

    def test_pdf_handles_wide_tables_with_long_cells(self):
        header = tuple(f"Coluna {index}" for index in range(8))
        long_text = "Avaliação muito longa com observações e acentuação: " * 12
        rows = (header,) + tuple(
            (f"Disciplina {index}",) + (long_text,) * 7
            for index in range(8)
        )

        pdf = render_pdf("Histórico Escolar", rows)

        self.assertTrue(pdf.startswith(b"%PDF-"))
        self.assertGreaterEqual(len(re.findall(rb"/Type\s*/Page(?!s)", pdf)), 2)

    def test_csv_has_bom_headers_and_formula_protection(self):
        content = render_csv("Notas", (
            ("Fórmula", "=1+1"),
            ("Negativo", "-2"),
            ("Espaço", "  =1+1"),
            ("Nova linha", "\n=1+1"),
        ))

        self.assertTrue(content.startswith(b"\xef\xbb\xbf"))
        text = content.decode("utf-8-sig")
        self.assertTrue(text.startswith("Notas\r\n"))
        self.assertIn("'=1+1", text)
        self.assertIn("'-2", text)
        self.assertIn("'  =1+1", text)
        self.assertIn("'\n=1+1", text)
        self.assertIn("Fórmula", text)


class QueryExportsCallbackTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.exports = QueryExports(ttl_seconds=60)

    def test_button_callback_is_opaque_and_short(self):
        data = self.exports.button(
            7, "Notas 2026", (("Disciplina", "Nota"), ("Cálculo", "10"))
        ).inline_keyboard[0][0].callback_data

        self.assertRegex(data, r"^export:[A-Za-z0-9_-]{20,}$")
        self.assertLessEqual(len(data), 64)
        self.assertNotIn("Notas", data)
        self.assertNotIn("Cálculo", data)

    async def test_menu_opens_new_message_with_formats(self):
        token = _token(self.exports.button(7, "Notas", (("A", "B"),)))
        update, context = _update(7, f"export:{token}"), _context()

        await self.exports._handle_callback(update, context)

        update.callback_query.answer.assert_awaited_once()
        context.bot.send_message.assert_awaited_once()
        kwargs = context.bot.send_message.await_args.kwargs
        callbacks = [
            button.callback_data
            for row in kwargs["reply_markup"].inline_keyboard
            for button in row
        ]
        self.assertEqual(
            callbacks,
            [f"export:{token}:pdf", f"export:{token}:xlsx",
             f"export:{token}:csv", f"export:{token}:cancel"],
        )

    async def test_owner_cannot_use_someone_elses_snapshot(self):
        token = _token(self.exports.button(7, "Notas", (("A", "B"),)))
        update, context = _update(8, f"export:{token}"), _context()

        await self.exports._handle_callback(update, context)

        update.callback_query.answer.assert_awaited_once()
        self.assertIn("não está disponível", update.callback_query.answer.await_args.kwargs["text"])
        context.bot.send_message.assert_not_awaited()
        context.bot.send_document.assert_not_awaited()

    async def test_expired_snapshot_is_rejected(self):
        now = [100.0]
        exports = QueryExports(ttl_seconds=5, clock=lambda: now[0])
        token = _token(exports.button(7, "Notas", (("A", "B"),)))
        now[0] += 6
        update, context = _update(7, f"export:{token}"), _context()

        await exports._handle_callback(update, context)

        update.callback_query.answer.assert_awaited_once()
        self.assertIn("expirou", update.callback_query.answer.await_args.kwargs["text"])
        context.bot.send_message.assert_not_awaited()

    async def test_discard_user_invalidates_pending_snapshots(self):
        token = _token(self.exports.button(7, "Notas", (("A", "B"),)))
        self.exports.discard_user(7)
        update = _update(7, f"export:{token}")

        await self.exports._handle_callback(update, _context())

        self.assertIn("expirou", update.callback_query.answer.await_args.kwargs["text"])

    async def test_bounded_snapshots_drop_oldest(self):
        exports = QueryExports(max_snapshots=1)
        first = _token(exports.button(7, "Primeira", (("A",),)))
        second = _token(exports.button(7, "Segunda", (("B",),)))

        first_update = _update(7, f"export:{first}")
        await exports._handle_callback(first_update, _context())
        self.assertIn("expirou", first_update.callback_query.answer.await_args.kwargs["text"])

        second_update = _update(7, f"export:{second}")
        await exports._handle_callback(second_update, _context())
        second_update.callback_query.answer.assert_awaited_once()

    async def test_xlsx_document_is_actually_sent(self):
        token = _token(self.exports.button(
            7, "Notas 2026", (("Disciplina", "Nota"), ("Cálculo", "10"))
        ))
        update, context = _update(7, f"export:{token}:xlsx"), _context()

        await self.exports._handle_callback(update, context)

        update.callback_query.answer.assert_awaited_once()
        context.bot.send_document.assert_awaited_once()
        kwargs = context.bot.send_document.await_args.kwargs
        self.assertTrue(kwargs["document"].filename.endswith(".xlsx"))
        workbook = load_workbook(io.BytesIO(kwargs["document"].input_file_content))
        self.assertEqual(workbook.active["A2"].value, "Cálculo")
        self.assertIn("XLSX", kwargs["caption"])

    async def test_cancel_answers_once_without_sending_file(self):
        token = _token(self.exports.button(7, "Notas", (("A", "B"),)))
        update, context = _update(7, f"export:{token}:cancel"), _context()

        await self.exports._handle_callback(update, context)

        update.callback_query.answer.assert_awaited_once()
        update.callback_query.edit_message_text.assert_awaited_once_with("Exportação cancelada.")
        context.bot.send_document.assert_not_awaited()

    def test_register_adds_one_callback_handler(self):
        application = SimpleNamespace(add_handler=Mock())

        self.exports.register(application)

        application.add_handler.assert_called_once()
        self.assertIsInstance(application.add_handler.call_args.args[0], CallbackQueryHandler)


if __name__ == "__main__":
    unittest.main()
