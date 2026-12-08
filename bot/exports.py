"""Owner-scoped Telegram exports for SISAV query results.

Create one ``QueryExports()``, call ``register(application)``, and append
``exports.button(user_id, title, rows).inline_keyboard[0]`` to a result
keyboard.  The button opens PDF/XLSX/CSV choices.  Generation is local and
owner-private; call ``discard_user(user_id)`` from /remover.  No personal data
is logged.
"""

from __future__ import annotations

import asyncio
import csv
import io
import logging
import re
import secrets
import time
import unicodedata
import xml.sax.saxutils
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile
from telegram.ext import CallbackQueryHandler

logger = logging.getLogger(__name__)

TTL_SECONDS = 15 * 60
MAX_SNAPSHOTS = 256
CALLBACK_PREFIX = "export"
FORMATS = ("pdf", "xlsx", "csv")
_ILLEGAL_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


@dataclass(frozen=True)
class _Snapshot:
    owner_id: int
    title: str
    rows: tuple[tuple[str, ...], ...]
    filename: str
    created_at: float


class QueryExports:
    """Hold bounded, TTL-limited snapshots and serve their export callbacks."""

    def __init__(
        self,
        *,
        ttl_seconds: float = TTL_SECONDS,
        max_snapshots: int = MAX_SNAPSHOTS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_seconds <= 0 or max_snapshots <= 0:
            raise ValueError("ttl_seconds and max_snapshots must be positive")
        self._ttl = ttl_seconds
        self._max = max_snapshots
        self._clock = clock
        self._snapshots: OrderedDict[str, _Snapshot] = OrderedDict()

    def button(
        self, user_id: int, title: str, rows: Sequence[Sequence[object]]
    ) -> InlineKeyboardMarkup:
        """Store an owner-private snapshot and return the inline button."""
        self._prune()
        token = secrets.token_urlsafe(18)
        while token in self._snapshots:
            token = secrets.token_urlsafe(18)
        if len(self._snapshots) >= self._max:
            self._snapshots.popitem(last=False)
        rows = tuple(tuple("" if cell is None else str(cell) for cell in row) for row in (rows or ()))
        self._snapshots[token] = _Snapshot(
            user_id, str(title), rows, _filename(title), self._clock()
        )
        return InlineKeyboardMarkup(
            [[InlineKeyboardButton("📤 Exportar", callback_data=f"{CALLBACK_PREFIX}:{token}")]]
        )

    def register(self, application) -> None:
        application.add_handler(
            CallbackQueryHandler(
                self._handle_callback,
                pattern=rf"^{CALLBACK_PREFIX}:[A-Za-z0-9_-]+(?::(?:pdf|xlsx|csv|cancel))?$",
            )
        )

    def discard_user(self, user_id: int) -> None:
        """Invalidate every pending export owned by ``user_id``."""
        for token in [
            token
            for token, snapshot in self._snapshots.items()
            if snapshot.owner_id == user_id
        ]:
            self._snapshots.pop(token, None)

    def _prune(self) -> None:
        now = self._clock()
        for token in [
            token
            for token, snapshot in self._snapshots.items()
            if now - snapshot.created_at > self._ttl
        ]:
            self._snapshots.pop(token, None)

    async def _handle_callback(self, update, context) -> None:
        query = update.callback_query
        if query is None:
            return
        answered = False

        async def answer(text: str | None = None, *, alert: bool = False) -> None:
            nonlocal answered
            if not answered:
                answered = True
                try:
                    await query.answer(text=text, show_alert=alert)
                except Exception:
                    logger.warning("Failed to answer export callback")

        chat, user = update.effective_chat, update.effective_user
        if chat is None or chat.type != "private" or user is None:
            await answer("Disponível apenas na conversa privada.", alert=True)
            return

        parts = (query.data or "").split(":")
        if len(parts) < 2 or parts[0] != CALLBACK_PREFIX:
            await answer("Exportação inválida.", alert=True)
            return
        token, kind = parts[1], parts[2] if len(parts) > 2 else ""
        self._prune()
        snapshot = self._snapshots.get(token)
        if snapshot is None:
            await answer("Esta exportação expirou. Gere a consulta novamente.", alert=True)
            return
        if snapshot.owner_id != user.id:
            await answer("Esta exportação não está disponível.", alert=True)
            return

        if not kind:
            await answer()
            try:
                await self._menu(context, chat.id, token)
            except Exception as exc:
                logger.error("Failed to send export menu: %s", type(exc).__name__)
                await self._error(context, chat.id)
            return
        if kind == "cancel":
            await answer()
            try:
                await query.edit_message_text("Exportação cancelada.")
            except Exception:
                logger.warning("Failed to edit cancelled export message")
            return
        if kind not in FORMATS:
            await answer("Formato de exportação inválido.", alert=True)
            return

        await answer()
        try:
            content = await asyncio.to_thread(_render, kind, snapshot.title, snapshot.rows)
            await context.bot.send_document(
                chat_id=chat.id,
                document=InputFile(io.BytesIO(content), filename=f"{snapshot.filename}.{kind}"),
                caption=f"{snapshot.title} — {kind.upper()}"[:1000],
            )
        except Exception as exc:
            logger.error("Export generation failed for %s: %s", kind, type(exc).__name__)
            await self._error(context, chat.id)

    @staticmethod
    async def _menu(context, chat_id: int, token: str) -> None:
        base = f"{CALLBACK_PREFIX}:{token}"
        await context.bot.send_message(
            chat_id=chat_id,
            text="📤 Exportar\n\nEscolha o formato do arquivo:",
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton("📄 PDF", callback_data=f"{base}:pdf"),
                    InlineKeyboardButton("📊 XLSX", callback_data=f"{base}:xlsx"),
                ],
                [
                    InlineKeyboardButton("🧾 CSV", callback_data=f"{base}:csv"),
                    InlineKeyboardButton("Cancelar", callback_data=f"{base}:cancel"),
                ],
            ]),
        )

    @staticmethod
    async def _error(context, chat_id: int) -> None:
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text="❌ Não foi possível gerar o arquivo. Tente novamente.",
            )
        except Exception:
            logger.warning("Failed to send export error message")


def _filename(title: str) -> str:
    base = re.sub(r"[\x00-\x1f\[\]/\\:*?\"<>|]+", " ", str(title))
    return re.sub(r"\s+", " ", base).strip(" .")[:80] or "exportacao"


def _render(kind: str, title: str, rows: Sequence[Sequence[str]]) -> bytes:
    if kind == "pdf":
        return render_pdf(title, rows)
    if kind == "xlsx":
        return render_xlsx(title, rows)
    if kind == "csv":
        return render_csv(title, rows)
    raise ValueError(f"unsupported export format: {kind}")


def _pdf_text(value: object) -> str:
    """Keep WinAnsi accented text; drop symbols the built-in font cannot draw."""
    out: list[str] = []
    text = unicodedata.normalize("NFC", str(value)).replace("\r\n", "\n").replace("\r", "\n")
    for character in text:
        if character == "\n":
            out.append(character)
            continue
        if character == "\t":
            out.append(" ")
            continue
        try:
            character.encode("cp1252")
        except UnicodeEncodeError:
            category = unicodedata.category(character)
            if category[0] in "SC":
                out.append(" ")
            elif category[0] != "M":
                out.append("?")
        else:
            if unicodedata.category(character)[0] != "C":
                out.append(character)
    return "".join(out)


def _paragraph(value: object, style: ParagraphStyle) -> Paragraph:
    text = xml.sax.saxutils.escape(_pdf_text(value)).replace("\n", "<br/>")
    return Paragraph(text or " ", style)


def render_pdf(title: str, rows: Sequence[Sequence[str]]) -> bytes:
    """Render a paginated landscape A4 PDF with repeated table headers."""
    rows = tuple(rows or ())
    pagesize = landscape(A4)
    buffer = io.BytesIO()
    document = SimpleDocTemplate(
        buffer, pagesize=pagesize,
        leftMargin=15 * mm, rightMargin=15 * mm,
        topMargin=15 * mm, bottomMargin=15 * mm,
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "ExportTitle", parent=styles["Heading2"],
        fontName="Helvetica-Bold", fontSize=13, leading=16, spaceAfter=6,
    )
    body = ParagraphStyle(
        "ExportBody", parent=styles["BodyText"],
        fontName="Helvetica", fontSize=8.5, leading=10.5,
    )
    header = ParagraphStyle("ExportHeader", parent=body, fontName="Helvetica-Bold")
    story = [_paragraph(title, title_style), Spacer(1, 2 * mm)]

    if not rows or not any(rows):
        story.append(_paragraph("Nenhum registro.", body))
    else:
        width = max(len(row) for row in rows)
        is_table = width > 1 or len(rows) > 1
        table_rows = []
        for index, row in enumerate(rows):
            style = header if index == 0 and len(rows) > 1 else body
            table_rows.append([_paragraph(row[c] if c < len(row) else "", style) for c in range(width)])
        if is_table:
            weights = [
                min(max(max([len(_pdf_text(row[c])) if c < len(row) else 0 for row in rows] + [4]), 6), 30)
                for c in range(width)
            ]
            available = pagesize[0] - 30 * mm - 2 * mm
            col_widths = [available * weight / sum(weights) for weight in weights]
            table = Table(
                table_rows, colWidths=col_widths,
                repeatRows=1 if len(rows) > 1 else 0, splitInRow=1, hAlign="LEFT",
            )
            style_commands = [
                ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 3),
                ("RIGHTPADDING", (0, 0), (-1, -1), 3),
                ("TOPPADDING", (0, 0), (-1, -1), 2),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            ]
            if len(rows) > 1:
                style_commands.append(("BACKGROUND", (0, 0), (-1, 0), colors.whitesmoke))
            table.setStyle(TableStyle(style_commands))
            story.append(table)
        else:
            story.extend(_paragraph(row[0] if row else "", body) for row in rows)

    document.build(story)
    return buffer.getvalue()


def _formula_like(text: str) -> bool:
    stripped = text.lstrip()
    return bool(stripped) and stripped[0] in "=+-@"


def _safe_text(value: object) -> str:
    text = _ILLEGAL_XML.sub("", "" if value is None else str(value))
    return "'" + text if _formula_like(text) else text


def render_xlsx(title: str, rows: Sequence[Sequence[str]]) -> bytes:
    """Render one readable sheet; formula-like values stay plain text."""
    rows = tuple(tuple(_safe_text(cell) for cell in row) for row in (rows or ()))
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = _filename(title)[:31].strip(" '") or "Exportação"
    for row_index, row in enumerate(rows, 1):
        for column_index, value in enumerate(row, 1):
            cell = sheet.cell(row=row_index, column=column_index, value=value)
            cell.data_type = "s"
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            if row_index == 1 and len(rows) > 1:
                cell.font = Font(bold=True)
    if rows:
        width = max(len(row) for row in rows)
        for column in range(1, width + 1):
            longest = max([len(row[column - 1]) if column - 1 < len(row) else 0 for row in rows] + [8])
            sheet.column_dimensions[get_column_letter(column)].width = min(max(longest + 2, 10), 60)
        if len(rows) > 1:
            sheet.freeze_panes = "A2"
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def render_csv(title: str, rows: Sequence[Sequence[str]]) -> bytes:
    """Render UTF-8 CSV with a BOM and formula-injection protection."""
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\r\n")
    writer.writerow([_safe_text(title)])
    for row in rows or ():
        writer.writerow([_safe_text(cell) for cell in row])
    return ("\ufeff" + stream.getvalue()).encode("utf-8")


__all__ = ["QueryExports", "render_csv", "render_pdf", "render_xlsx"]
