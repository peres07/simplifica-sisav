"""Tests for the new plain-text academic history report."""

from decimal import Decimal
from unittest import TestCase

from bot.history_report import (
    HISTORY_HEADER,
    SECTION_CONCLUDED,
    SECTION_ONGOING,
    SECTION_OTHER,
    SECTION_UPCOMING,
    format_history,
    history_rows,
)
from scraper.parser import AcademicHistory, SubjectGrade


def _history() -> AcademicHistory:
    return AcademicHistory(
        by_year={
            2024: [
                SubjectGrade(
                    name="TRANCADA",
                    code="777",
                    status="TRANCADO",
                    year=2024,
                    curricular_series=1,
                ),
            ],
            2025: [
                SubjectGrade(
                    name="CÁLCULO",
                    code="001",
                    status="APROVADO",
                    year=2025,
                    curricular_series=1,
                    final_grade=Decimal("9.0"),
                ),
                SubjectGrade(
                    name="FÍSICA",
                    code="002",
                    status="REPROVADO",
                    year=2025,
                    curricular_series=1,
                    final_grade=Decimal("3.0"),
                ),
            ],
            2026: [
                SubjectGrade(
                    name="PROGRAMAÇÃO",
                    code="12027",
                    status="CURSANDO",
                    year=2026,
                    curricular_series=2,
                    evaluations={
                        "Avaliação 1-1": "8.0",
                        "Nota final": "10.0",
                    },
                ),
                SubjectGrade(
                    name="ESTÁGIO",
                    code="12028",
                    status="CURSANDO",
                    year=2026,
                    curricular_series=2,
                    evaluations={"Média Final": "9.5"},
                ),
                SubjectGrade(
                    name="DISPENSADA",
                    code="900",
                    status="DISPENSADO",
                    year=2026,
                    curricular_series=2,
                ),
            ],
        },
        current_year=2026,
        curriculum_total=10,
        unassigned=[
            SubjectGrade(
                name="ÁLGEBRA",
                code="010",
                status="A CURSAR",
                curricular_series=3,
            ),
            SubjectGrade(
                name="OPTATIVA",
                code="9000",
                status="APROVADO",
                final_grade=Decimal("9.0"),
            ),
        ],
    )


def _rows_by_code(rows: list[list[str]]) -> dict[str, list[str]]:
    return {row[3]: row for row in rows[1:]}


class HistoryRowsTest(TestCase):
    def test_header_and_shared_section_ordering(self):
        rows = history_rows(_history())

        self.assertEqual(rows[0], list(HISTORY_HEADER))
        self.assertEqual(
            [row[0] for row in rows[1:]],
            [SECTION_CONCLUDED] * 4
            + [SECTION_ONGOING] * 2
            + [SECTION_UPCOMING]
            + [SECTION_OTHER],
        )

    def test_export_row_columns(self):
        by_code = _rows_by_code(history_rows(_history()))

        self.assertEqual(
            by_code["001"],
            [
                SECTION_CONCLUDED,
                "2025",
                "1ª",
                "001",
                "CÁLCULO",
                "9,0",
                "APROVADO",
                "",
            ],
        )

    def test_concluded_failures_and_aproveitamentos_are_kept(self):
        by_code = _rows_by_code(history_rows(_history()))

        self.assertEqual(by_code["002"][0], SECTION_CONCLUDED)
        self.assertEqual(by_code["002"][5], "3,0")
        self.assertEqual(by_code["002"][6], "REPROVADO")

        self.assertEqual(by_code["900"][0], SECTION_CONCLUDED)
        self.assertEqual(by_code["900"][6], "DISPENSADO")

        text = "\n".join(format_history(_history()))
        self.assertIn("REPROVADO", text)
        self.assertIn("DISPENSADO (aproveitamento)", text)

    def test_cursando_shows_evaluations_and_preserves_final_grade(self):
        by_code = _rows_by_code(history_rows(_history()))

        programacao = by_code["12027"]
        self.assertEqual(programacao[0], SECTION_ONGOING)
        self.assertEqual(programacao[5], "")
        self.assertEqual(programacao[6], "CURSANDO")
        self.assertEqual(
            programacao[7],
            "Avaliação 1-1: 8,0; Nota final: 10,0",
        )

        estagio = by_code["12028"]
        self.assertEqual(estagio[5], "9,5")

        text = "\n".join(format_history(_history()))
        self.assertIn(
            "Avaliações: Avaliação 1-1: 8,0; Nota final: 10,0",
            text,
        )
        self.assertIn("Nota: 9,5", text)

    def test_upcoming_has_blank_year_and_series(self):
        by_code = _rows_by_code(history_rows(_history()))

        algebra = by_code["010"]
        self.assertEqual(algebra[0], SECTION_UPCOMING)
        self.assertEqual(algebra[1], "")
        self.assertEqual(algebra[2], "3ª")

        text = "\n".join(format_history(_history()))
        self.assertIn("3ª série", text)

    def test_unknown_assigned_status_is_not_claimed_as_cursando(self):
        by_code = _rows_by_code(history_rows(_history()))

        trancada = by_code["777"]
        self.assertEqual(trancada[0], SECTION_OTHER)
        self.assertEqual(trancada[6], "TRANCADO")
        text = "\n".join(format_history(_history()))
        self.assertIn("Outras situações", text)
        self.assertIn("TRANCADO", text)

    def test_bare_aproveitamento_equivalencia_and_transfer_are_concluded(self):
        history = AcademicHistory(
            by_year={
                2024: [
                    SubjectGrade(
                        name="APROVEITAMENTO",
                        code="950",
                        status="APROVEITAMENTO",
                        year=2024,
                    ),
                    SubjectGrade(
                        name="EQUIVALÊNCIA",
                        code="951",
                        status="EQUIVALÊNCIA",
                        year=2024,
                    ),
                    SubjectGrade(
                        name="TRANSFERIDA",
                        code="952",
                        status="TRANSFERIDO",
                        year=2024,
                    ),
                ]
            },
            current_year=2026,
        )

        by_code = _rows_by_code(history_rows(history))
        for code in ("950", "951", "952"):
            self.assertEqual(by_code[code][0], SECTION_CONCLUDED)

        self.assertIn("aproveitamento", "\n".join(format_history(history)))

    def test_cancelled_and_unknown_statuses_go_to_outras_situacoes(self):
        history = AcademicHistory(
            by_year={
                2025: [
                    SubjectGrade(
                        name="CANCELADA",
                        code="701",
                        status="CANCELADO",
                        year=2025,
                    ),
                    SubjectGrade(
                        name="TRANCADA",
                        code="702",
                        status="TRANCADO",
                        year=2025,
                    ),
                    SubjectGrade(
                        name="DESCONHECIDA",
                        code="703",
                        status="STATUS NOVO",
                        year=2025,
                    ),
                ]
            },
            current_year=2026,
        )

        by_code = _rows_by_code(history_rows(history))
        for code in ("701", "702", "703"):
            self.assertEqual(by_code[code][0], SECTION_OTHER)

    def test_blank_status_only_active_for_current_year(self):
        history = AcademicHistory(
            by_year={
                2024: [
                    SubjectGrade(
                        name="SEM STATUS ANTIGA",
                        code="801",
                        status="",
                        year=2024,
                    )
                ],
                2026: [
                    SubjectGrade(
                        name="SEM STATUS ATUAL",
                        code="802",
                        status="",
                        year=2026,
                        evaluations={"Avaliação 1-1": "7.0"},
                    )
                ],
            },
            current_year=2026,
        )

        by_code = _rows_by_code(history_rows(history))
        self.assertEqual(by_code["802"][0], SECTION_ONGOING)
        self.assertEqual(by_code["801"][0], SECTION_OTHER)

    def test_outras_situacoes_is_absent_for_typical_account(self):
        history = AcademicHistory(
            by_year={
                2025: [
                    SubjectGrade(
                        name="APROVADA",
                        code="1",
                        status="APROVADO",
                        year=2025,
                        final_grade=Decimal("9.0"),
                    )
                ],
                2026: [
                    SubjectGrade(
                        name="CURSANDO",
                        code="2",
                        status="CURSANDO",
                        year=2026,
                    )
                ],
            },
            current_year=2026,
            unassigned=[
                SubjectGrade(
                    name="FUTURA",
                    code="3",
                    status="A CURSAR",
                    curricular_series=2,
                )
            ],
        )

        text = "\n".join(format_history(history))
        self.assertIn("Concluídas", text)
        self.assertIn("Cursando", text)
        self.assertIn("Próximas", text)
        self.assertNotIn("Outras situações", text)

    def test_approved_row_without_year_stays_concluded(self):
        by_code = _rows_by_code(history_rows(_history()))

        optativa = by_code["9000"]
        self.assertEqual(optativa[0], SECTION_CONCLUDED)
        self.assertEqual(optativa[1], "")


class FormatHistoryTest(TestCase):
    def test_sections_are_plain_text(self):
        chunks = format_history(_history())
        self.assertIsInstance(chunks, list)

        text = "\n".join(chunks)
        for heading in (
            "Concluídas",
            "Cursando",
            "Próximas",
            "Outras situações",
        ):
            self.assertIn(heading, text)
        self.assertNotIn("<b>", text)
        self.assertNotIn("<pre>", text)

    def test_partial_history_warning_is_reported(self):
        history = _history()
        history.summary_complete = False
        history.failed_years = [2024]

        text = "\n".join(format_history(history))
        self.assertIn("Dados parciais", text)
        self.assertIn("2024", text)

    def test_empty_history_is_readable(self):
        text = "\n".join(
            format_history(
                AcademicHistory(by_year={}, current_year=2026)
            )
        )
        self.assertIn("Nenhuma disciplina encontrada.", text)

    def test_long_history_is_split_for_telegram(self):
        subjects = [
            SubjectGrade(
                name=f"Disciplina {index}",
                code=str(index),
                status="APROVADO",
                year=2026,
                final_grade=Decimal("8.0"),
            )
            for index in range(300)
        ]
        history = AcademicHistory(
            by_year={2026: subjects}, current_year=2026
        )

        chunks = format_history(history)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 3500 for chunk in chunks))
        self.assertIn("Disciplina 299", "\n".join(chunks))
