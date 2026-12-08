import logging
from datetime import datetime
from html import escape

from cryptography.fernet import InvalidToken
from telegram import Message, Update
from telegram.ext import (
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
from services.academic_summary import laurea_progress, summarize
from utils.cryptography import CryptoService
from .academic_report import format_final_grades, format_notes, format_summary

logger = logging.getLogger(__name__)

# Conversation states for /cadastrar
RA, PASSWORD = range(2)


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

    # ==================================================================
    # Simple command handlers
    # ==================================================================

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Welcome message with quick-start instructions."""
        await update.message.reply_text(
            "👋 *Bem-vindo ao Bot de Notas UEM!*\n\n"
            "Este bot monitora suas notas no portal SAV da UEM "
            "e te notifica automaticamente sobre qualquer alteração.\n\n"
            "*Comandos:*\n"
            "📝 /cadastrar — Cadastrar ou atualizar credenciais\n"
            "📊 /notas — Consultar notas do ano atual ou de um ano informado\n"
            "📈 /medias — Ver IRA e faixas de nota\n"
            "📋 /faltas — Consultar faltas agora\n"
            "ℹ️ /status — Status do seu cadastro\n"
            "🗑️ /remover — Remover seus dados\n"
            "❓ /ajuda — Lista completa\n\n"
            "Para começar, use /cadastrar",
            parse_mode="Markdown",
        )

    async def ajuda(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Full command reference."""
        await update.message.reply_text(
            "📖 *Comandos Disponíveis*\n\n"
            "📝 /cadastrar — Cadastrar RA e senha do portal\n"
            "📊 `/notas [ano]` — Consultar notas (padrão: ano atual)\n"
            "📈 `/medias [ano]` — Resumo e faixas de nota (padrão: todos os anos)\n"
            "🎓 `/gradecurricular TOTAL` — Informar o total de matérias para a láurea\n"
            "📋 /faltas — Consultar faltas/frequência agora\n"
            "ℹ️ /status — Ver seu cadastro e monitoramento\n"
            "🗑️ /remover — Apagar todos os seus dados\n"
            "❓ /ajuda — Mostrar esta mensagem\n\n"
            "Após o cadastro, o monitoramento é automático!",
            parse_mode="Markdown",
        )

    async def private_only(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_text("Use este comando na conversa privada com o bot.")

    async def notas(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Show evaluations for one year and a summary across the entire course."""
        await self._academic_report(update, context, show_evaluations=True)

    async def medias(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Show final-grade bands, optionally filtered by year."""
        await self._academic_report(update, context, show_evaluations=False)

    async def _academic_report(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        *,
        show_evaluations: bool,
    ) -> None:
        message = update.message
        args = context.args or []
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
                "❌ Você não está cadastrado.\n\nUse /cadastrar para se registrar.",
            )
            return

        try:
            password = self.crypto.decrypt(user.encrypted_password)
        except InvalidToken:
            await message.reply_text("❌ O bot não conseguiu ler sua senha salva. Use /cadastrar.")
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
                "Use /cadastrar para atualizá-las.",
                parse_mode="Markdown",
            )
            return
        except PortalError as exc:
            if isinstance(exc, AmbiguousCourseError):
                await message.reply_text("O SISAV encontrou mais de um curso sem indicar qual é o atual.")
            if show_evaluations:
                await self._notes_without_summary(message, user.ra, password, year)
            elif not isinstance(exc, AmbiguousCourseError):
                await message.reply_text("❌ Não foi possível consultar o histórico no SISAV.")
            return

        if show_evaluations and year is None:
            year = history.current_year
        years = ", ".join(map(str, sorted(history.by_year, reverse=True)))
        if year is not None and year not in history.by_year:
            available = f" Anos disponíveis: {years}." if years and not show_evaluations else ""
            if year in history.failed_years:
                await message.reply_text(f"A consulta das notas de {year} falhou no SISAV.{available}")
            else:
                await message.reply_text(f"O SISAV não retornou notas para {year}.{available}")
            if not show_evaluations:
                return

        if show_evaluations and year in history.by_year:
            grades = []
            for subject in history.by_year[year]:
                evaluations = subject.evaluations
                if not evaluations and subject.final_grade is not None:
                    evaluations = {"Média final": str(subject.final_grade).replace(".", ",")}
                grades.append((subject.name, evaluations))
            if year in history.failed_years:
                await message.reply_text(
                    "As avaliações detalhadas não estão disponíveis; veja as notas finais do histórico."
                )
            for chunk in format_notes(year, grades):
                await message.reply_text(chunk)

        all_grades = list(history.unassigned)
        for offered in sorted(history.by_year):
            all_grades.extend(
                subject for subject in history.by_year[offered] if subject.grade_source != "notes"
            )
        overall = summarize(all_grades) if history.summary_complete else None
        progress = laurea_progress(all_grades) if history.summary_complete else None
        distribution = None
        if not show_evaluations:
            distribution = overall if year is None else summarize(history.by_year[year])
        curriculum_total = history.curriculum_total
        if overall is not None and curriculum_total is None:
            curriculum_total = await self.db.get_curriculum_total(telegram_id, user.ra)
        summary = format_summary(overall, progress, curriculum_total, distribution)
        if distribution is not None:
            period = "Todos os anos" if year is None else f"Ano letivo: {year}"
            if not history.summary_complete:
                period += " · dados parciais"
            summary = f"📊 <b>{period}</b>\n\n{summary}"
        if history.course:
            summary = f"🎓 <b>{escape(history.course)}</b>\n\n{summary}"
        if years:
            summary = f"{summary}\n\nAnos disponíveis: {years}."
        await message.reply_text(summary, parse_mode="HTML")
        if distribution is not None:
            for chunk in format_final_grades(distribution):
                await message.reply_text(chunk)

    async def _notes_without_summary(
        self, message: Message, ra: str, password: str, year: int | None
    ) -> None:
        """Keep single-year notes available when the full history fails."""
        try:
            grades = await self.grade_service.fetch_grades(ra, password, year=year)
        except PortalError:
            await message.reply_text("❌ Não foi possível consultar as notas no SISAV.")
            return

        await message.reply_text(
            "O histórico completo está indisponível; o IRA e a láurea não foram calculados."
        )
        selected_year = year if year is not None else datetime.now().year
        for chunk in format_notes(selected_year, grades.items()):
            await message.reply_text(chunk)

    async def gradecurricular(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Record the total required components when SISAV does not report it."""
        telegram_id = update.effective_user.id
        user = await self.db.get_user(telegram_id)
        if user is None:
            await update.message.reply_text("❌ Você não está cadastrado. Use /cadastrar.")
            return
        args = context.args or []
        if (
            len(args) != 1
            or not args[0].isascii()
            or not args[0].isdigit()
            or len(args[0]) > 4
            or int(args[0]) < 1
        ):
            await update.message.reply_text(
                "Use /gradecurricular TOTAL com a quantidade de matérias da sua matriz inteira, "
                "incluindo as que ainda faltam cursar. Exemplo: /gradecurricular 48."
            )
            return
        total = int(args[0])
        if await self.db.set_curriculum_total(telegram_id, user.ra, total):
            await update.message.reply_text(
                f"Grade curricular salva com {total} matérias. Veja a estimativa em /medias."
            )
        else:
            await update.message.reply_text("Seu cadastro mudou. Consulte /status e tente novamente.")

    async def faltas(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Fetch and display absences/frequency immediately."""
        telegram_id = update.effective_user.id
        user = await self.db.get_user(telegram_id)

        if user is None:
            await update.message.reply_text(
                "❌ Você não está cadastrado.\n\nUse /cadastrar para se registrar.",
            )
            return

        await update.message.reply_text("🔄 Consultando faltas no portal...")

        try:
            password = self.crypto.decrypt(user.encrypted_password)
            absences = await self.scraper.fetch_absences(user.ra, password)

            if absences:
                parts = ["📋 Faltas e Frequência:"]
                for subject, data in absences.items():
                    items = "\n".join(
                        f"  ▪️ {k}: {v}" for k, v in data.items()
                    )
                    parts.append(f"\n📚 {subject}\n{items}")
                await update.message.reply_text("\n".join(parts))
            else:
                await update.message.reply_text(
                    "Nenhum registro de faltas encontrado.",
                )
        except PortalError:
            await update.message.reply_text("❌ Não foi possível consultar as faltas no SISAV.")

    async def status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Show user registration and monitoring status."""
        telegram_id = update.effective_user.id
        user = await self.db.get_user(telegram_id)

        if user is None:
            await update.message.reply_text(
                "❌ Você não está cadastrado.\n\nUse /cadastrar para se registrar.",
            )
            return

        grades = user.get_grades()
        total_subjects = len(grades)
        total_grades = sum(len(evals) for evals in grades.values())

        def _fmt(dt):
            return dt.strftime("%d/%m/%Y %H:%M") if dt else "Nunca"

        text = (
            f"ℹ️ *Status do Cadastro*\n\n"
            f"📋 *Cadastro:* {'✅ Ativo' if user.is_active else '❌ Inativo'}\n"
            f"🔢 *RA:* `{user.ra}`\n"
            f"📅 *Criado em:* {_fmt(user.created_at)}\n"
            f"🔄 *Última sincronização:* {_fmt(user.last_sync)}\n"
            f"🔔 *Última notificação:* {_fmt(user.last_notification)}\n"
            f"📚 *Disciplinas:* {total_subjects}\n"
            f"📊 *Total de notas:* {total_grades}\n"
            f"⚙️ *Monitoramento:* {'✅ Ativo' if user.monitoring_active else '❌ Inativo'}\n"
            f"⏱️ *Intervalo:* {user.check_interval}s\n"
            f"❌ *Falhas consecutivas:* {user.consecutive_failures}"
        )

        await update.message.reply_text(text, parse_mode="Markdown")

    async def remover(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Delete user data and stop monitoring."""
        telegram_id = update.effective_user.id
        user = await self.db.get_user(telegram_id)

        if user is None:
            await update.message.reply_text("❌ Você não está cadastrado.")
            return

        await self.monitor.stop_monitoring(context.application, telegram_id)
        await self.db.delete_user(telegram_id)

        await update.message.reply_text(
            "🗑️ *Cadastro removido com sucesso!*\n\n"
            "Todos os seus dados foram apagados.\n"
            "Se quiser se cadastrar novamente, use /cadastrar.",
            parse_mode="Markdown",
        )
        logger.info("User %s removed their account", telegram_id)

    # ==================================================================
    # /cadastrar conversation
    # ==================================================================

    async def cadastrar_start(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        """Begin the registration conversation — ask for RA."""
        await update.message.reply_text(
            "📝 *Cadastro de Credenciais*\n\n"
            "Digite seu *RA* (ex.: ra123456):",
            parse_mode="Markdown",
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
            "Use /remover para apagar o cadastro.",
            parse_mode="Markdown",
        )
        return PASSWORD

    async def cadastrar_password(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        """Receive password, validate against portal, save credentials."""
        password = update.message.text
        ra: str = context.user_data["ra"]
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
                "tente novamente com /cadastrar",
                parse_mode="Markdown",
            )
            logger.warning("Invalid credentials for user %s", telegram_id)

        except PortalError as exc:
            await update.message.reply_text(
                "❌ *Erro ao conectar ao portal.*\n\nTente novamente mais tarde com /cadastrar.",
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
        await update.message.reply_text(
            "Cadastro cancelado. Use /cadastrar quando quiser tentar novamente.",
        )
        return ConversationHandler.END

    # ==================================================================
    # Registration
    # ==================================================================

    def register(self, application) -> None:
        """Register all handlers with the Telegram Application."""
        # Simple commands
        application.add_handler(CommandHandler("start", self.start))
        application.add_handler(CommandHandler("ajuda", self.ajuda))
        private_commands = {
            "notas": self.notas,
            "medias": self.medias,
            "gradecurricular": self.gradecurricular,
            "faltas": self.faltas,
            "status": self.status,
            "remover": self.remover,
        }
        for command, callback in private_commands.items():
            application.add_handler(CommandHandler(command, callback, filters.ChatType.PRIVATE))
        application.add_handler(
            CommandHandler(
                ["cadastrar", *private_commands], self.private_only, filters.ChatType.GROUPS
            )
        )

        # /cadastrar conversation
        conv_handler = ConversationHandler(
            entry_points=[CommandHandler("cadastrar", self.cadastrar_start, filters.ChatType.PRIVATE)],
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
            fallbacks=[CommandHandler("cancelar", self.cadastrar_cancel)],
        )
        application.add_handler(conv_handler)
