import logging
from datetime import datetime
from html import escape, unescape

from cryptography.fernet import InvalidToken
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.error import BadRequest
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from database.repository import Database
from scraper.client import AmbiguousCourseError, LoginError, PortalError, ScraperClient
from scheduler.monitor import GradeMonitor
from services.grade_service import GradeService
from services.academic_summary import GRADE_BANDS, laurea_progress, summarize
from services.notification import split_message
from utils.cryptography import CryptoService
from .academic_report import format_notes, format_summary
from .exports import QueryExports
from .history_report import format_history, history_rows

logger = logging.getLogger(__name__)

# Conversation states for /cadastrar
RA, PASSWORD = range(2)
NOTIFICATION_CATEGORIES = {
    "grades": "Alterações de notas",
    "changelog": "Changelogs",
    "errors": "Falhas no monitoramento",
}


def menu_buttons(menu: str, *rows: tuple[tuple[str, str], ...]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(text, callback_data=f"{menu}:{action}") for text, action in row]
        for row in rows
    ])


def profile_buttons(*rows: tuple[tuple[str, str], ...]) -> InlineKeyboardMarkup:
    return menu_buttons("perfil", *rows)


class BotHandlers:
    """All Telegram command and conversation handlers.

    Dependencies are injected via the constructor so handlers are fully
    testable without a live bot instance.
    """

    def __init__(
        self,
        db: Database,
        scraper: ScraperClient,
        crypto: CryptoService,
        grade_service: GradeService,
        monitor: GradeMonitor,
    ) -> None:
        self.db = db
        self.scraper = scraper
        self.crypto = crypto
        self.grade_service = grade_service
        self.monitor = monitor
        self.exports = QueryExports()

    # ==================================================================
    # Simple command handlers
    # ==================================================================

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Welcome the student with shortcuts to the bot's features."""
        send = (
            update.callback_query.edit_message_text
            if update.callback_query else update.effective_message.reply_text
        )
        await send(
            "👋 Bem-vindo ao Simplifica SISAV!\n\n"
            "Consulte notas, faltas e histórico da UEM e receba avisos de alterações. "
            "Para se cadastrar, toque em Perfil.",
            reply_markup=menu_buttons(
                "inicio",
                (("📊 Notas", "notas"), ("📈 Médias", "medias")),
                (("📋 Faltas", "faltas"), ("🎓 Histórico", "historico")),
                (("👤 Perfil", "perfil"), ("❓ Ajuda", "ajuda")),
            ),
        )

    async def start_action(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        await query.answer()
        if update.effective_chat is None or update.effective_chat.type != "private":
            return
        actions = {
            "menu": self.start,
            "notas": self.notas,
            "medias": self.medias,
            "faltas": self.faltas,
            "historico": self.historico,
            "perfil": self.perfil,
            "ajuda": self.ajuda,
        }
        await actions[query.data.split(":", 1)[1]](update, context)

    async def ajuda(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Full command reference."""
        await update.effective_message.reply_text(
            "📖 *Comandos Disponíveis*\n\n"
            "👤 /perfil — Adicionar, atualizar, consultar ou remover seu cadastro\n"
            "📊 `/notas [ano]` — Consultar notas (padrão: ano atual)\n"
            "📈 `/medias [ano]` — Resumo e faixas de nota (padrão: todos os anos)\n"
            "📋 /faltas — Consultar faltas/frequência agora\n"
            "🎓 /historico — Ver disciplinas concluídas, em andamento e a cursar\n"
            "❓ /ajuda — Mostrar esta mensagem\n\n"
            "Após o cadastro, o monitoramento é automático!",
            parse_mode="Markdown",
        )

    async def private_only(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_text("Use este comando na conversa privada com o bot.")

    async def _reply_report(
        self,
        message: Message,
        user_id: int,
        title: str,
        chunks: list[str],
        rows: list[list[str]],
        *,
        parse_mode: str | None = None,
    ) -> None:
        keyboard = self.exports.button(user_id, title, rows)
        for chunk in chunks:
            await message.reply_text(chunk, parse_mode=parse_mode, reply_markup=keyboard)

    async def notas(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Show evaluations for one academic year."""
        await self._academic_report(update, context, show_evaluations=True)

    async def medias(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Show final-grade bands, optionally filtered by year."""
        await self._academic_report(update, context, show_evaluations=False)

    async def historico(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Show the school transcript and the current year's evaluations."""
        message = update.effective_message
        user_id = update.effective_user.id
        user = await self.db.get_user(user_id)
        if user is None:
            await message.reply_text("❌ Você não está cadastrado. Use /perfil para adicionar seu cadastro.")
            return

        try:
            password = self.crypto.decrypt(user.encrypted_password)
        except InvalidToken:
            await message.reply_text("❌ O bot não conseguiu ler sua senha salva. Use /perfil.")
            return

        await message.reply_text("🔄 Consultando o Histórico Escolar no portal...")
        try:
            history = await self.grade_service.fetch_academic_history(
                user.ra, password, include_details=True
            )
        except LoginError:
            await message.reply_text("❌ Falha no login do SISAV. Use /perfil para atualizar suas credenciais.")
            return
        except AmbiguousCourseError:
            await message.reply_text("O SISAV encontrou mais de um curso sem indicar qual é o atual.")
            return
        except PortalError:
            await message.reply_text("❌ Não foi possível consultar o Histórico Escolar no SISAV.")
            return

        await self._reply_report(
            message, user_id, "Histórico Escolar", format_history(history), history_rows(history)
        )

    async def _academic_report(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        *,
        show_evaluations: bool,
    ) -> None:
        message = update.effective_message
        args = [] if update.callback_query else (context.args or [])
        year = None
        if args:
            if (
                len(args) != 1
                or len(args[0]) != 4
                or not args[0].isascii()
                or not args[0].isdigit()
                or not 1900 <= int(args[0]) <= 2099
            ):
                command = "/notas" if show_evaluations else "/medias"
                await message.reply_text(
                    f"Use {command} ou {command} ANO (ex.: {command} 2024)."
                )
                return
            year = int(args[0])

        telegram_id = update.effective_user.id
        user = await self.db.get_user(telegram_id)

        if user is None:
            await message.reply_text(
                "❌ Você não está cadastrado.\n\nUse /perfil para adicionar seu cadastro.",
            )
            return

        try:
            password = self.crypto.decrypt(user.encrypted_password)
        except InvalidToken:
            await message.reply_text("❌ O bot não conseguiu ler sua senha salva. Use /perfil.")
            return

        await message.reply_text("🔄 Consultando notas no portal...")
        try:
            history = await self.grade_service.fetch_academic_history(
                user.ra, password, include_details=show_evaluations, detail_year=year
            )
        except LoginError:
            await message.reply_text(
                "❌ *Falha no login!*\n\n"
                "Suas credenciais podem estar incorretas. "
                "Use /perfil para atualizá-las.",
                parse_mode="Markdown",
            )
            return
        except PortalError as exc:
            if show_evaluations:
                await self._annual_notes(message, telegram_id, user.ra, password, year)
            elif isinstance(exc, AmbiguousCourseError):
                await message.reply_text("O SISAV encontrou mais de um curso sem indicar qual é o atual.")
            else:
                await message.reply_text("❌ Não foi possível consultar o histórico no SISAV.")
            return

        if show_evaluations and year is None:
            year = history.current_year
        years = ", ".join(map(str, sorted(history.by_year, reverse=True)))
        if year is not None and year not in history.by_year:
            available = f" Anos disponíveis: {years}." if years else ""
            if year in history.failed_years:
                notice = f"A consulta das notas de {year} falhou no SISAV.{available}"
            else:
                notice = f"O SISAV não retornou notas para {year}.{available}"
            await message.reply_text(notice)
            return

        if show_evaluations:
            grades = []
            for subject in history.by_year[year]:
                evaluations = subject.evaluations
                if not evaluations and subject.final_grade is not None:
                    evaluations = {"Média final": str(subject.final_grade).replace(".", ",")}
                grades.append((subject.name, evaluations))
            await self._reply_notes(message, telegram_id, year, grades)
            return

        all_grades = list(history.unassigned)
        for offered in sorted(history.by_year):
            all_grades.extend(
                subject for subject in history.by_year[offered] if subject.grade_source != "notes"
            )
        overall = summarize(all_grades) if history.summary_complete else None
        progress = laurea_progress(all_grades) if history.summary_complete else None
        distribution = overall if year is None else summarize(history.by_year[year])
        curriculum_total = history.curriculum_total
        summary = format_summary(overall, progress, curriculum_total, distribution)
        pending = len({
            subject.code or subject.name.casefold()
            for subject in history.by_year.get(history.current_year, [])
            if subject.is_in_progress
        })
        pending_label = f"Disciplinas em andamento ({history.current_year})"
        pending_value = str(pending) if history.summary_complete else "indisponível: histórico parcial"
        summary = f"{summary}\n\n<b>{pending_label}:</b> {pending_value}"
        if distribution is not None:
            period = "Todos os anos" if year is None else f"Ano letivo: {year}"
            if not history.summary_complete:
                period += " · dados parciais"
            summary = f"📊 <b>{period}</b>\n\n{summary}"
        if history.course:
            summary = f"🎓 <b>{escape(history.course)}</b>\n\n{summary}"
        if years:
            summary = f"{summary}\n\nAnos disponíveis: {years}."
        rows = [["Indicador", "Valor"]]
        if history.course:
            rows.append(["Curso", history.course])
        if distribution is not None:
            rows.extend([[label, str(count)] for label, count in zip(GRADE_BANDS, distribution.bands)])
            rows.append(["Total de matérias com nota final", str(distribution.graded_count)])
        for line in format_summary(overall, progress, curriculum_total).splitlines():
            label, _, value = unescape(line.replace("<b>", "").replace("</b>", "")).partition(": ")
            if label:
                rows.append([label, value])
        rows.append([pending_label, pending_value])
        if years:
            rows.append(["Anos disponíveis", years])
        title = f"Médias de {year}" if year is not None else "Médias — todos os anos"
        await self._reply_report(message, telegram_id, title, [summary], rows, parse_mode="HTML")

    async def _annual_notes(
        self, message: Message, user_id: int, ra: str, password: str, year: int | None
    ) -> None:
        """Keep single-year notes available when the full history fails."""
        try:
            grades = await self.grade_service.fetch_grades(ra, password, year=year)
        except PortalError:
            await message.reply_text("❌ Não foi possível consultar as notas no SISAV.")
            return

        selected_year = year if year is not None else datetime.now().year
        await self._reply_notes(message, user_id, selected_year, list(grades.items()))

    async def _reply_notes(
        self, message: Message, user_id: int, year: int, grades: list[tuple[str, dict[str, str]]]
    ) -> None:
        rows = [["Disciplina", "Avaliação", "Nota"]]
        for subject, evaluations in grades:
            rows.extend([subject, name, value] for name, value in evaluations.items())
            if not evaluations:
                rows.append([subject, "Nenhuma nota registrada", ""])
        await self._reply_report(message, user_id, f"Notas de {year}", format_notes(year, grades), rows)

    async def perfil(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        context.user_data.pop("profile_removal", None)
        user = await self.db.get_user(update.effective_user.id)
        if user is None:
            text = "👤 Meu perfil\n\nVocê ainda não tem cadastro no bot."
            actions = ((("Adicionar cadastro", "cadastrar"),),)
        else:
            text = "👤 Meu perfil\n\nO que você quer fazer?"
            actions = (
                (("Ver status", "status"),),
                (("Notificações", "notificacoes"),),
                (("Atualizar cadastro", "cadastrar"),),
                (("Remover cadastro", "remover"),),
            )
        buttons = InlineKeyboardMarkup([
            *profile_buttons(*actions).inline_keyboard,
            [InlineKeyboardButton("Voltar ao início", callback_data="inicio:menu")],
        ])
        if update.callback_query:
            await update.callback_query.edit_message_text(text, reply_markup=buttons)
        else:
            await update.message.reply_text(text, reply_markup=buttons)

    async def profile_action(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        await query.answer()
        if update.effective_chat is None or update.effective_chat.type != "private":
            return
        action = query.data.split(":", 1)[1]
        if action in {"menu", "cancelar"}:
            await self.perfil(update, context)
        elif action == "status":
            await self.status(update, context)
        elif action == "notificacoes":
            await self._notifications(update, edit=False)
        elif action == "remover":
            context.user_data["profile_removal"] = query.message.message_id
            await query.edit_message_text(
                "Remover o cadastro, as notas salvas e parar o monitoramento?",
                reply_markup=profile_buttons((("Confirmar", "confirmar"), ("Voltar", "menu"))),
            )
        elif action == "confirmar":
            if context.user_data.get("profile_removal") == query.message.message_id:
                await self.remover(update, context)
            else:
                await self.perfil(update, context)

    async def _notifications(self, update: Update, *, edit: bool) -> None:
        user_id = update.effective_user.id
        if await self.db.get_user(user_id) is None:
            await update.effective_message.reply_text("Use /perfil para adicionar um cadastro primeiro.")
            return

        disabled = await self.db.notification_opt_outs(user_id)
        rows = []
        for category, label in NOTIFICATION_CATEGORIES.items():
            enabled = category not in disabled
            state = "✅ Ligado" if enabled else "🔕 Desligado"
            rows.append([InlineKeyboardButton(
                f"{label} · {state}", callback_data=f"notificacoes:{category}:{int(not enabled)}"
            )])
        rows.append([InlineKeyboardButton("Voltar ao perfil", callback_data="perfil:menu")])
        buttons = InlineKeyboardMarkup(rows)
        text = "🔔 Notificações\n\nToque em uma opção para ligar ou desligar os avisos automáticos."
        if edit:
            try:
                await update.callback_query.edit_message_text(text, reply_markup=buttons)
            except BadRequest as exc:
                if "message is not modified" not in str(exc).casefold():
                    raise
        else:
            await update.effective_message.reply_text(text, reply_markup=buttons)

    async def notification_action(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        await query.answer()
        if update.effective_chat is None or update.effective_chat.type != "private":
            return
        _, category, enabled = query.data.split(":")
        if not await self.db.set_notification(update.effective_user.id, category, enabled == "1"):
            await update.effective_message.reply_text("Não foi possível salvar a preferência. Abra /perfil e tente novamente.")
            return
        await self._notifications(update, edit=True)

    async def faltas(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Fetch and display absences/frequency immediately."""
        message = update.effective_message
        telegram_id = update.effective_user.id
        user = await self.db.get_user(telegram_id)

        if user is None:
            await message.reply_text(
                "❌ Você não está cadastrado.\n\nUse /perfil para adicionar seu cadastro.",
            )
            return

        await message.reply_text("🔄 Consultando faltas no portal...")

        try:
            password = self.crypto.decrypt(user.encrypted_password)
            absences = await self.scraper.fetch_absences(user.ra, password)

            if absences:
                parts = ["📋 Faltas e Frequência:"]
                rows = [["Disciplina", "Código", "Situação", "Faltas", "Limite", "Restantes", "Excesso"]]
                for subject, data in absences.items():
                    taken = data.get("faltas", "")
                    limit = data.get("max_faltas")
                    balance = ""
                    excess = ""
                    lines = [f"📚 {subject}", f"▪️ Faltas registradas: {taken or 'não informadas'}"]
                    lines.append(f"▪️ Máximo de faltas: {limit or 'não informado'}")
                    if limit is not None and taken.isascii() and taken.isdecimal():
                        remaining = int(limit) - int(taken)
                        balance = str(max(0, remaining))
                        lines.append(f"▪️ Faltas restantes: {balance}")
                        if remaining < 0:
                            excess = str(-remaining)
                            lines.append(f"⚠️ Acima do limite: {excess}")
                    if data.get("situacao"):
                        lines.append(f"▪️ Situação: {data['situacao']}")
                    if data.get("codigo"):
                        lines.append(f"▪️ Código: {data['codigo']}")
                    parts.append("\n".join(lines))
                    rows.append([
                        subject, data.get("codigo", ""), data.get("situacao", ""),
                        taken, limit or "", balance, excess,
                    ])
                await self._reply_report(
                    message, telegram_id, "Faltas e Frequência",
                    split_message("\n\n".join(parts), max_len=3500), rows,
                )
            else:
                await message.reply_text(
                    "Nenhum registro de faltas encontrado.",
                )
        except PortalError:
            await message.reply_text("❌ Não foi possível consultar as faltas no SISAV.")

    async def status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Show user registration and monitoring status."""
        telegram_id = update.effective_user.id
        user = await self.db.get_user(telegram_id)

        if user is None:
            await self.perfil(update, context)
            return

        grades = user.get_grades()
        total_subjects = len(grades)
        total_grades = sum(len(evals) for evals in grades.values())

        def _fmt(dt):
            return dt.strftime("%d/%m/%Y %H:%M") if dt else "Nunca"

        text = (
            f"ℹ️ *Status do Cadastro*\n\n"
            f"📋 *Cadastro:* {'✅ Ativo' if user.is_active else '❌ Inativo'}\n"
            f"📅 *Criado em:* {_fmt(user.created_at)}\n"
            f"🔄 *Última sincronização:* {_fmt(user.last_sync)}\n"
            f"🔔 *Última notificação:* {_fmt(user.last_notification)}\n"
            f"📚 *Disciplinas:* {total_subjects}\n"
            f"📊 *Total de notas:* {total_grades}\n"
            f"⚙️ *Monitoramento:* {'✅ Ativo' if user.monitoring_active else '❌ Inativo'}\n"
            f"⏱️ *Intervalo:* {user.check_interval}s\n"
            f"❌ *Falhas consecutivas:* {user.consecutive_failures}"
        )

        await update.callback_query.edit_message_text(
            text, parse_mode="Markdown", reply_markup=profile_buttons((("Voltar", "menu"),))
        )

    async def remover(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Delete user data and stop monitoring."""
        telegram_id = update.effective_user.id
        user = await self.db.get_user(telegram_id)

        if user is not None:
            await self.monitor.stop_monitoring(context.application, telegram_id)
            await self.db.delete_user(telegram_id)
            self.exports.discard_user(telegram_id)
            logger.info("User %s removed their account", telegram_id)
        context.user_data.pop("profile_removal", None)
        await update.callback_query.edit_message_text(
            "Cadastro removido. O monitoramento foi encerrado." if user else "Você ainda não tem cadastro.",
            reply_markup=profile_buttons((("Voltar ao perfil", "menu"),)),
        )

    # ==================================================================
    # /cadastrar conversation
    # ==================================================================

    async def cadastrar_start(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        """Begin the registration conversation — ask for RA."""
        await update.callback_query.answer()
        if update.effective_chat is None or update.effective_chat.type != "private":
            return ConversationHandler.END
        context.user_data.pop("profile_removal", None)
        context.user_data.pop("ra", None)
        await update.callback_query.edit_message_text(
            "📝 *Cadastro de Credenciais*\n\n"
            "Digite seu *RA* (ex.: ra123456):",
            parse_mode="Markdown",
            reply_markup=profile_buttons((("Cancelar", "cancelar"),)),
        )
        return RA

    async def cadastrar_ra(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        """Receive RA, validate, then ask for password."""
        ra = update.message.text.strip().lower()

        if not ra:
            await update.message.reply_text(
                "❌ RA inválido! O RA não pode estar vazio.\n\nDigite seu RA novamente:",
            )
            return RA

        context.user_data["ra"] = ra

        await update.message.reply_text(
            "Agora digite sua *senha* do portal SAV:\n\n"
            "O bot usa essa senha para consultar o SISAV e monitorar suas notas. "
            "Use /perfil para apagar o cadastro.",
            parse_mode="Markdown",
            reply_markup=profile_buttons((("Cancelar", "cancelar"),)),
        )
        return PASSWORD

    async def cadastrar_password(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        """Receive password, validate against portal, save credentials."""
        password = update.message.text
        ra: str = context.user_data.pop("ra")
        telegram_id = update.effective_user.id

        logger.info("Registration attempt for user %s (RA: %s)", telegram_id, ra)

        await update.message.reply_text("🔄 Validando credenciais no portal...")

        try:
            # Validate by actually fetching grades
            await self.scraper.fetch_grades(ra, password)

            # Encrypt and persist
            encrypted = self.crypto.encrypt(password)
            existing = await self.db.get_user(telegram_id)

            if existing:
                if existing.ra != ra:
                    self.exports.discard_user(telegram_id)
                await self.db.update_user(
                    telegram_id,
                    ra=ra,
                    encrypted_password=encrypted,
                    is_active=True,
                    consecutive_failures=0,
                )
                await self.monitor.start_monitoring(
                    context.application, telegram_id
                )
                await update.message.reply_text(
                    "✅ *Credenciais atualizadas!*\n\n"
                    "O monitoramento automático foi reiniciado.",
                    parse_mode="Markdown",
                )
            else:
                await self.db.save_user(telegram_id, ra, encrypted)
                await self.monitor.start_monitoring(
                    context.application, telegram_id
                )
                await update.message.reply_text(
                    "✅ *Cadastro realizado!*\n\n"
                    "Suas notas serão monitoradas automaticamente "
                    "e você receberá alertas sobre qualquer alteração.",
                    parse_mode="Markdown",
                )

            logger.info("Registration successful for user %s", telegram_id)

        except LoginError:
            await update.message.reply_text(
                "❌ *RA ou senha inválidos!*\n\n"
                "Verifique suas credenciais no portal SAV e "
                "tente novamente pelo /perfil.",
                parse_mode="Markdown",
            )
            logger.warning("Invalid credentials for user %s", telegram_id)

        except PortalError as exc:
            await update.message.reply_text(
                "❌ *Erro ao conectar ao portal.*\n\nTente novamente mais tarde pelo /perfil.",
                parse_mode="Markdown",
            )
            logger.error(
                "Portal error during registration for user %s: %s",
                telegram_id,
                exc,
            )

        except Exception as exc:
            await update.message.reply_text(
                "❌ *Erro inesperado.* Tente novamente mais tarde.",
                parse_mode="Markdown",
            )
            logger.error(
                "Unexpected error during registration for user %s: %s",
                telegram_id,
                exc,
                exc_info=True,
            )

        return ConversationHandler.END

    async def cadastrar_cancel(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        """Cancel the registration conversation."""
        context.user_data.pop("ra", None)
        if update.callback_query:
            await update.callback_query.answer()
        await self.perfil(update, context)
        return ConversationHandler.END

    # ==================================================================
    # Registration
    # ==================================================================

    def register(self, application) -> None:
        """Register all handlers with the Telegram Application."""
        # Simple commands
        application.add_handler(CommandHandler("start", self.start, filters.ChatType.PRIVATE))
        application.add_handler(CommandHandler("ajuda", self.ajuda))
        private_commands = {
            "notas": self.notas,
            "medias": self.medias,
            "faltas": self.faltas,
            "historico": self.historico,
        }
        for command, callback in private_commands.items():
            application.add_handler(CommandHandler(command, callback, filters.ChatType.PRIVATE))
        application.add_handler(
            CommandHandler(
                ["start", "perfil", *private_commands], self.private_only, filters.ChatType.GROUPS
            )
        )

        # /cadastrar conversation
        conv_handler = ConversationHandler(
            entry_points=[CallbackQueryHandler(self.cadastrar_start, pattern=r"^perfil:cadastrar$")],
            states={
                RA: [
                    MessageHandler(
                        filters.TEXT & ~filters.COMMAND, self.cadastrar_ra
                    )
                ],
                PASSWORD: [
                    MessageHandler(
                        filters.TEXT & ~filters.COMMAND,
                        self.cadastrar_password,
                    )
                ],
            },
            fallbacks=[
                CallbackQueryHandler(self.cadastrar_cancel, pattern=r"^perfil:cancelar$"),
                CommandHandler(["cancelar", "perfil"], self.cadastrar_cancel, filters.ChatType.PRIVATE),
            ],
        )
        application.add_handler(conv_handler)
        application.add_handler(CommandHandler(
            ["perfil", "cadastrar", "remover", "status"],
            self.perfil, filters.ChatType.PRIVATE,
        ))
        application.add_handler(CallbackQueryHandler(
            self.profile_action, pattern=r"^perfil:(menu|status|notificacoes|remover|confirmar|cancelar)$"
        ))
        application.add_handler(CallbackQueryHandler(
            self.notification_action, pattern=r"^notificacoes:(grades|changelog|errors):[01]$"
        ))
        application.add_handler(CallbackQueryHandler(
            self.start_action, pattern=r"^inicio:(menu|notas|medias|faltas|historico|perfil|ajuda)$"
        ))
        self.exports.register(application)
