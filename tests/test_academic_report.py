from decimal import Decimal
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock

from bot.academic_report import format_summary
from bot.handlers import BotHandlers
from scraper.client import PortalError
from scraper.parser import AcademicHistory, SubjectGrade
from services.academic_summary import LaureaProgress, laurea_progress, laurea_target, summarize


def subject(grade, hours, name="Disciplina", code=None, taken_at_uem=True, grade_source="transcript"):
    return SimpleNamespace(
        name=name,
        evaluations={"Média Final": str(grade)} if grade is not None else {},
        final_grade=Decimal(grade) if grade is not None else None,
        workload=hours,
        code=code,
        taken_at_uem=taken_at_uem,
        grade_source=grade_source,
        is_in_progress=False,
    )


class AcademicSummaryTest(TestCase):
    def test_grade_band_boundaries_and_weighted_average(self):
        grades = [
            subject("5.9", 10, code="1"), subject("6.0", 10, code="2"),
            subject("7.0", 10, code="3"), subject("8.0", 10, code="4"),
            subject("9.0", 10, code="5"), subject("9.99", 10, code="6"),
            subject("10.0", 40, code="7"), subject(None, 300, code="8"),
        ]
        summary = summarize(grades)
        self.assertEqual(summary.bands, (1, 1, 1, 1, 2, 1))
        self.assertEqual(summary.weighted_average, Decimal("8.589"))

    def test_missing_workload_prevents_partial_ira(self):
        summary = summarize([subject("6.0", 30), subject("9.0", None)])
        self.assertIsNone(summary.weighted_average)
        self.assertEqual(summary.missing_workloads, 1)
        self.assertIn("Sem carga horária para 1", format_summary(summary, LaureaProgress(1, 1, 0), None))

    def test_laurea_uses_full_curriculum_and_ceiling(self):
        summary = summarize([subject("9", 30), subject("8", 30)])
        self.assertEqual(laurea_target(10), 7)
        text = format_summary(summary, LaureaProgress(1, 1, 0), 10)
        self.assertIn("Até 3 podem ficar abaixo de 9,0", text)
        self.assertIn("Ainda podem ficar abaixo de 9,0: 2", text)

    def test_laurea_does_not_double_count_repeated_disciplines_or_credits(self):
        progress = laurea_progress([
            subject("5", 30, "Repetida", "123"),
            subject("9", 30, "Repetida", "123"),
            subject(None, 30, "Repetida", "123"),
            subject("10", 30, "Dispensada", "456", taken_at_uem=False),
        ])
        self.assertEqual(progress, LaureaProgress(1, 0, 1))

    def test_retake_counts_once_in_table_and_both_uem_attempts_contribute_to_ira(self):
        summary = summarize([
            subject("5", 30, code="0123"),
            subject("9", 30, code="123"),
            subject("10", 30, code="456", taken_at_uem=False),
        ])
        self.assertEqual(summary.bands, (0, 0, 0, 0, 1, 0))
        self.assertEqual(summary.weighted_average, Decimal("7"))


class AcademicCommandTest(IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = SimpleNamespace(
            get_user=AsyncMock(return_value=SimpleNamespace(ra="ra1", encrypted_password="encrypted")),
            delete_user=AsyncMock(return_value=True),
        )
        self.service = SimpleNamespace(
            fetch_academic_history=AsyncMock(return_value=SimpleNamespace(
                by_year={2025: [subject("9.0", 30, "Antiga")], 2026: [subject("8.0", 60, "Atual")]},
                current_year=2026,
                curriculum_total=10,
                summary_complete=True,
                failed_years=[],
                unassigned=[],
                course=None,
            )),
            fetch_grades=AsyncMock(return_value={"Antiga": {"Média Final": "9.0"}}),
        )
        self.handlers = BotHandlers(self.db, None, Mock(), self.service, None)
        self.update = SimpleNamespace(
            effective_user=SimpleNamespace(id=42),
            message=SimpleNamespace(reply_text=AsyncMock()),
            callback_query=None,
        )
        self.update.effective_message = self.update.message

    def replies(self):
        return "\n".join(c.args[0] for c in self.update.message.reply_text.await_args_list)

    def assert_export_button(self):
        keyboard = self.update.message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertIn("Exportar", keyboard[0][0].text)

    async def test_faltas_shows_remaining_above_limit_and_missing_limit(self):
        self.handlers.scraper = SimpleNamespace(fetch_absences=AsyncMock(return_value={
            "Cálculo": {"faltas": "3", "max_faltas": "8"},
            "Física": {"faltas": "9", "max_faltas": "8"},
            "Química": {"faltas": "1"},
        }))
        await self.handlers.faltas(self.update, SimpleNamespace())
        self.assertIn("Máximo de faltas: 8\n▪️ Faltas restantes: 5", self.replies())
        self.assertIn("Faltas restantes: 0\n⚠️ Acima do limite: 1", self.replies())
        self.assertIn("Química\n▪️ Faltas registradas: 1\n▪️ Máximo de faltas: não informado", self.replies())
        self.assert_export_button()

    async def test_notas_shows_loading_and_only_evaluations_for_the_requested_year(self):
        await self.handlers.notas(self.update, SimpleNamespace(args=["2025"]))
        self.assertIn("Notas de 2025", self.replies())
        self.assertIn("Antiga", self.replies())
        self.assertNotIn("Atual", self.replies())
        self.assertNotIn("IRA", self.replies())
        self.assertNotIn("láurea", self.replies())
        self.assertEqual(self.update.message.reply_text.await_count, 2)
        self.assertIn("Consultando notas", self.update.message.reply_text.await_args_list[0].args[0])
        self.assert_export_button()

    async def test_notas_defaults_to_current_school_year(self):
        await self.handlers.notas(self.update, SimpleNamespace(args=[]))
        self.assertIn("Notas de 2026", self.replies())
        self.assertIn("Atual", self.replies())
        self.assertNotIn("Antiga", self.replies())

    async def test_medias_defaults_to_all_years_and_filters_only_the_table(self):
        await self.handlers.medias(self.update, SimpleNamespace(args=[]))
        self.assertIn("<b>Total:</b> 2", self.replies())
        self.assertIn("8,0 a 8,9 · <b>1</b>", self.replies())
        self.assertNotIn("<pre>", self.replies())
        self.assertNotIn("Atual", self.replies())
        self.assertEqual(self.update.message.reply_text.await_count, 2)
        self.update.message.reply_text.reset_mock()
        await self.handlers.medias(self.update, SimpleNamespace(args=["2025"]))
        self.assertIn("<b>Total:</b> 1", self.replies())
        self.assertIn("IRA (todos os anos):</b> 8,33", self.replies())
        self.assertIn("9,0 a 9,9 · <b>1</b>", self.replies())
        self.assertNotIn("Antiga", self.replies())
        self.assert_export_button()

    async def test_medias_counts_only_active_current_year_even_with_an_old_year_filter(self):
        history = self.service.fetch_academic_history.return_value
        history.by_year[2025].append(SubjectGrade("Em andamento no passado", status="CURSANDO"))
        history.by_year[2026].extend([
            SubjectGrade("Atual com avaliação", status="CURSANDO", evaluations={"Prova": "9.0"}),
            SubjectGrade("Atual sem avaliação", status="Matriculada"),
            SubjectGrade("Futura", status="A CURSAR"),
            SubjectGrade("Cancelada", status="CANCELADA"),
        ])
        await self.handlers.medias(self.update, SimpleNamespace(args=["2025"]))
        self.assertIn("Disciplinas em andamento (2026):</b> 2", self.replies())

    async def test_historico_uses_only_the_transcript_and_includes_future_subjects(self):
        self.service.fetch_academic_history.return_value = AcademicHistory(
            by_year={
                2025: [SubjectGrade("Concluída", final_grade=Decimal("9.2"), status="APROVADO", year=2025)],
                2026: [SubjectGrade("Em andamento", evaluations={"Prova": "8.1"}, status="CURSANDO", year=2026)],
            },
            current_year=2026,
            unassigned=[SubjectGrade("Próxima disciplina", status="A CURSAR", curricular_series=3)],
        )
        await self.handlers.historico(self.update, SimpleNamespace())
        self.service.fetch_academic_history.assert_awaited_once_with("ra1", self.handlers.crypto.decrypt.return_value)
        for expected in ("2025", "2026", "Concluída", "9,2", "Em andamento", "Próxima disciplina"):
            self.assertIn(expected, self.replies())
        self.assertNotIn("Prova", self.replies())
        self.assert_export_button()

    async def test_notes_fallback_does_not_claim_history_is_complete(self):
        self.service.fetch_academic_history.side_effect = PortalError()
        await self.handlers.notas(self.update, SimpleNamespace(args=["2025"]))
        self.assertIn("Notas de 2025", self.replies())
        self.assertNotIn("IRA", self.replies())

    async def test_notes_can_use_transcript_when_evaluations_are_unavailable(self):
        history = self.service.fetch_academic_history.return_value
        history.by_year[2025][0].evaluations = {}
        history.failed_years = [2025]
        await self.handlers.notas(self.update, SimpleNamespace(args=["2025"]))
        self.assertIn("Média final: 9,0", self.replies())
        self.assertNotIn("IRA", self.replies())

    async def test_notas_includes_subjects_only_present_in_the_annual_report(self):
        history = self.service.fetch_academic_history.return_value
        history.by_year[2025].append(subject("10", None, "Só no boletim", grade_source="notes"))
        await self.handlers.notas(self.update, SimpleNamespace(args=["2025"]))
        self.assertIn("Só no boletim", self.replies())
        self.assertNotIn("IRA", self.replies())

    async def test_curriculum_total_comes_from_transcript(self):
        await self.handlers.medias(self.update, SimpleNamespace(args=[]))
        self.assertIn("Na grade de 10 matérias", self.replies())

    async def test_start_menu_offers_shortcuts_and_medias_uses_all_years(self):
        context = SimpleNamespace(args=None, user_data={})
        await self.handlers.start(self.update, context)
        rows = self.update.message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual([button.callback_data for row in rows for button in row], [
            "inicio:notas", "inicio:medias", "inicio:faltas", "inicio:historico", "inicio:perfil", "inicio:ajuda",
        ])
        self.update.callback_query = SimpleNamespace(answer=AsyncMock(), data="inicio:medias")
        self.update.effective_chat = SimpleNamespace(type="private")
        await self.handlers.start_action(self.update, context)
        self.update.callback_query.answer.assert_awaited_once()
        self.assertIn("Todos os anos", self.replies())

    async def test_profile_removal_requires_confirmation_from_same_message(self):
        query = SimpleNamespace(
            answer=AsyncMock(), edit_message_text=AsyncMock(),
            data="perfil:remover", message=SimpleNamespace(message_id=1),
        )
        self.update.callback_query = query
        self.update.effective_chat = SimpleNamespace(type="private")
        self.handlers.monitor = SimpleNamespace(stop_monitoring=AsyncMock())
        context = SimpleNamespace(user_data={}, application=None)
        await self.handlers.profile_action(self.update, context)
        self.db.delete_user.assert_not_awaited()
        buttons = query.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual(buttons[0][0].callback_data, "perfil:confirmar")
        query.data = "perfil:confirmar"
        await self.handlers.profile_action(self.update, context)
        self.db.delete_user.assert_awaited_once_with(42)

    async def test_profile_can_start_and_cancel_registration_with_buttons(self):
        self.db.get_user.return_value = None
        self.update.callback_query = None
        self.update.effective_chat = SimpleNamespace(type="private")
        context = SimpleNamespace(user_data={})
        await self.handlers.perfil(self.update, context)
        buttons = self.update.message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual(buttons[0][0].callback_data, "perfil:cadastrar")

        self.update.callback_query = SimpleNamespace(
            answer=AsyncMock(), edit_message_text=AsyncMock(),
        )
        await self.handlers.cadastrar_start(self.update, context)
        self.assertIn("Digite seu", self.update.callback_query.edit_message_text.await_args.args[0])
        context.user_data["ra"] = "ra1"
        await self.handlers.cadastrar_cancel(self.update, context)
        self.assertNotIn("ra", context.user_data)

    async def test_profile_notification_menu_is_separate_and_updates_a_single_category(self):
        self.db.notification_opt_outs = AsyncMock(side_effect=[set(), {"changelog"}])
        self.db.set_notification = AsyncMock(return_value=True)
        query = SimpleNamespace(answer=AsyncMock(), edit_message_text=AsyncMock(), data="perfil:notificacoes")
        self.update.callback_query = query
        self.update.effective_chat = SimpleNamespace(type="private")
        context = SimpleNamespace(user_data={})

        await self.handlers.profile_action(self.update, context)
        rows = self.update.message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual(sum("Ligado" in row[0].text for row in rows), 3)
        query.edit_message_text.assert_not_awaited()

        query.data = "notificacoes:changelog:0"
        await self.handlers.notification_action(self.update, context)
        self.db.set_notification.assert_awaited_once_with(42, "changelog", False)
        rows = query.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertIn("Desligado", rows[1][0].text)

    async def test_year_not_offered_lists_available_years(self):
        await self.handlers.medias(self.update, SimpleNamespace(args=["2020"]))
        self.assertIn("Anos disponíveis: 2026, 2025", self.replies())
        self.assertNotIn("Matérias por faixa de nota", self.replies())

    async def test_incomplete_history_does_not_generate_partial_ira(self):
        self.service.fetch_academic_history.return_value.summary_complete = False
        await self.handlers.medias(self.update, SimpleNamespace(args=["2025"]))
        self.assertIn("<b>Total:</b> 1", self.replies())
        self.assertIn("o IRA e a láurea não foram calculados", self.replies())
