from decimal import Decimal
from unittest import TestCase

from bot.history_report import format_history, history_rows
from scraper.parser import AcademicHistory, SubjectGrade


class HistoryReportTest(TestCase):
    def setUp(self):
        self.history = AcademicHistory(
            current_year=2026,
            by_year={
                2025: [SubjectGrade("Cálculo", code="001", status="APROVADO", final_grade=Decimal("9.0"))],
                2026: [
                    SubjectGrade("Programação", status="CURSANDO", evaluations={"Prova": "8.1"}),
                    SubjectGrade("Física", status="CURSANDO", final_grade=Decimal("7.5")),
                    SubjectGrade("Estatística", status="REPROVADO", final_grade=Decimal("4.0")),
                    SubjectGrade("Só no boletim", status="MATRICULADO", grade_source="notes"),
                ],
            },
            unassigned=[SubjectGrade("Álgebra", status="A CURSAR", curricular_series=3)],
        )

    def test_groups_different_statuses_under_the_same_year(self):
        text = "\n".join(format_history(self.history))
        self.assertLess(text.index("📅 2025"), text.index("📅 2026"))
        previous, current = text.split("📅 2026")
        for label in ("Programação — CURSANDO", "Física — 7,5 · CURSANDO", "Estatística — 4,0 · REPROVADO"):
            self.assertIn(label, current)
        self.assertIn("Cálculo — 9,0 · APROVADO", previous)
        self.assertIn("Sem ano letivo · 3ª série", current)
        self.assertIn("Álgebra — A CURSAR", current)
        self.assertNotIn("Prova", text)
        self.assertNotIn("Só no boletim", text)

    def test_exports_follow_year_order_and_have_no_annual_evaluation_column(self):
        rows = history_rows(self.history)
        self.assertEqual(rows[0], ["Ano letivo", "Série", "Código", "Disciplina", "Nota", "Situação"])
        self.assertEqual([row[0] for row in rows[1:]], ["2025", "2026", "2026", "2026", ""])
        self.assertEqual(rows[2][3:], ["Programação", "", "CURSANDO"])
        self.assertEqual(rows[3][3:], ["Física", "7,5", "CURSANDO"])

    def test_empty_or_partial_history_is_explained(self):
        text = "\n".join(format_history(AcademicHistory({}, 2026, summary_complete=False)))
        self.assertIn("Dados parciais", text)
        self.assertIn("Nenhuma disciplina encontrada", text)

    def test_long_history_is_split(self):
        subjects = [SubjectGrade(f"Disciplina {n} " + "nome " * 20) for n in range(80)]
        chunks = format_history(AcademicHistory({2026: subjects}, 2026))
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 3500 for chunk in chunks))
