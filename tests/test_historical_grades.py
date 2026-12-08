import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Optional
from unittest.mock import patch
from urllib.parse import urlencode

import aiohttp

from scraper.client import (
    AmbiguousCourseError,
    PortalNavigationError,
    ScraperClient,
    TranscriptUnavailableError,
    _is_same_portal_url,
)
from scraper.parser import (
    AbsenceParser,
    AcademicHistory,
    GradeParser,
    SubjectGrade,
    SubjectGradeParser,
    find_consulta_link,
    find_transcript_link,
    has_grade_report_fragment,
    is_valid_transcript_student_id,
    parse_transcript,
    resolve_transcript_course,
    resolve_transcript_student_choice,
)
from services.grade_service import GradeService


FIXTURE = Path(__file__).resolve().parent.parent / "exemplo.html"

BASE = "https://npd.uem.br/sav"
HOME_URL = f"{BASE}/"
LOGIN_URL = f"{BASE}/auth/signIn/frmLogin"
TRANSCRIPT_URL = f"{BASE}/consultaHistorico"
COURSE_2012_URL = f"{BASE}/consultaHistorico?curso=2012-MATEMATICA"
COURSE_2014_URL = f"{BASE}/consultaHistorico?curso=2014-GEOGRAFIA"
NOTES_2012_URL = f"{BASE}/consultaNotas/notasAno?ano=2012"
NOTES_2020_URL = f"{BASE}/consultaNotas/notasAno?ano=2020"
FRAGMENT_URL = (
    f"{BASE}/consultaHistoricoAluno/mostraHistoricoAluno?"
    + urlencode({"alunoId": "123456"})
)
FRAGMENT_ENCODED_URL = (
    f"{BASE}/consultaHistoricoAluno/mostraHistoricoAluno?"
    + urlencode({"alunoId": "12+34"})
)


class _FakeResponse:
    def __init__(
        self,
        text: str = "",
        *,
        url: str = "",
        status: int = 200,
        headers: Optional[dict[str, str]] = None,
        history: tuple = (),
    ) -> None:
        self._text = text
        self.url = url
        self.status = status
        self.headers = headers or {}
        self.history = history

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        return None

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise aiohttp.ClientError(f"HTTP {self.status}")

    async def text(self) -> str:
        return self._text


class _FakeSession:
    def __init__(
        self,
        *,
        responses: Optional[dict[str, _FakeResponse]] = None,
        errors: Optional[dict[str, Exception]] = None,
        redirects: Optional[dict[str, str]] = None,
        login_text: str = "login successful",
        login_url: Optional[str] = None,
    ) -> None:
        self.responses = responses or {}
        self.errors = errors or {}
        self.redirects = redirects or {}
        self.login_text = login_text
        self.login_url = login_url
        self.get_urls: list[str] = []
        self.post_urls: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        return None

    def post(self, url: str, data: dict[str, str], proxy=None, **kwargs):
        self.post_urls.append(url)
        return _FakeResponse(
            self.login_text,
            url=self.login_url or url,
        )

    def get(self, url: str, proxy=None, **kwargs):
        self.get_urls.append(url)
        if url in self.errors:
            raise self.errors[url]
        if url in self.redirects:
            return _FakeResponse(
                "",
                url=url,
                status=302,
                headers={"Location": self.redirects[url]},
            )
        return self.responses.get(url, _FakeResponse("", url=url))


HOME_HTML = """
<html><body>
<nav>
<a href="/sav/consultaNotas/notasAno">Notas e faltas</a>
<a href="/sav/consultaHistorico">Histórico Escolar de Aluno</a>
</nav>
</body></html>
"""

NO_LINK_HTML = """
<html><body>
<nav><a href="/sav/consultaNotas/notasAno">Notas e faltas</a></nav>
</body></html>
"""

# Layout wrapper + two series tables + repeated header + separator rows.
TRANSCRIPT_HTML = """
<html><body>
<h2>Consulta Histórico de Aluno</h2>
<a href="/sav/consultaHistorico?curso=2012-MATEMATICA" class="selected">2012-MATEMATICA</a>
<a href="/sav/consultaHistorico?curso=2014-GEOGRAFIA">2014-GEOGRAFIA</a>
<div class="layout-wrapper">
<table>
  <tr><td>
    <table class="series">
      <thead><tr><th>ANO</th><th>DISCIPLINA</th><th>CH</th><th>NOTA</th><th>SITUAÇÃO</th></tr></thead>
      <tbody>
        <tr><td colspan="5">1ª série</td></tr>
        <tr><td></td><td>3870 - CÁLCULO DIFERENCIAL E INTEGRAL 1</td><td>204.0</td><td></td><td>A CURSAR</td></tr>
        <tr><td>2012</td><td>3874 - PSICOLOGIA DA EDUCAÇÃO A</td><td>68.0</td><td>8.0</td><td>APROVADO</td></tr>
        <tr><td></td><td>3872 - GEOMETRIA ANALÍTICA</td><td>102.0</td><td></td><td>A CURSAR</td></tr>
      </tbody>
    </table>
    <table class="series">
      <thead><tr><th>ANO</th><th>DISCIPLINA</th><th>CH</th><th>NOTA</th><th>SITUAÇÃO</th></tr></thead>
      <tbody>
        <tr><td colspan="5">2ª série</td></tr>
        <tr><th>ANO</th><th>DISCIPLINA</th><th>CH</th><th>NOTA</th><th>SITUAÇÃO</th></tr>
        <tr><td>2013</td><td>3875 - INTRODUÇÃO A PROBAB. E ESTATÍSTICA</td><td>85.0</td><td>5.5</td><td>APROVADO</td></tr>
        <tr><td>2013</td><td>4989 - INTRODUÇÃO AO SOFTWARE MATEMÁTICO</td><td>68.0</td><td>10.0</td><td>APROVADO</td></tr>
        <tr><td></td><td>9000 - OPTATIVA SEM ANO</td><td>60.0</td><td>9.0</td><td>APROVADO</td></tr>
      </tbody>
    </table>
  </td></tr>
</table>
</div>
<div>Carga Horária Total do Curso: 3000 horas</div>
</body></html>
"""

COURSE_PICKER_ONLY_HTML = """
<html><body>
<a href="/sav/consultaHistorico?curso=2012-MATEMATICA" class="selected">2012-MATEMATICA</a>
<a href="/sav/consultaHistorico?curso=2014-GEOGRAFIA">2014-GEOGRAFIA</a>
</body></html>
"""

CURRENT_PICKER_SCRIPT = """
<script>
function buscaHistoricoAluno(aluno) {
    jQuery.ajax({url:'https://npd.uem.br/sav/consultaHistoricoAluno/mostraHistoricoAluno', data:{'alunoId': aluno}, dataType:'html'});
}
</script>
"""

PICKER_HTML = f"""
<html><body>
<h2>Consulta Histórico de Aluno</h2>
<input type="button" id="123456" value="2012-MATEMATICA"
       onclick="buscaHistoricoAluno(this.id);">
{CURRENT_PICKER_SCRIPT}
</body></html>
"""

PICKER_ENCODED_HTML = PICKER_HTML.replace('id="123456"', 'id="12+34"')

PICKER_MULTIPLE_HTML = PICKER_HTML.replace(
    "</body>",
    '<input type="button" id="654321" value="2014-GEOGRAFIA" '
    'onclick="buscaHistoricoAluno(this.id);"></body>',
)

PICKER_INVALID_HTML = PICKER_HTML.replace('id="123456"', 'id="bad id"')

PICKER_WRONG_ONCLICK_HTML = PICKER_HTML.replace(
    'onclick="buscaHistoricoAluno(this.id);"',
    'onclick="alert(this.id);"',
)

NOTES_HTML = """
<table class="masterDetail">
<tbody>
<tr class="master">
<td data-label="Código: ">3874</td>
<td data-label="Disciplina: ">PSICOLOGIA DA EDUCAÇÃO A</td>
<td data-label="Situação: ">Aprovado</td>
<td data-label="Faltas: "><div>0</div></td>
</tr>
<tr class="detail">
<td colspan="3"></td>
<td><table><tbody>
<tr><td>Avaliação 1-1</td><td>8.0</td></tr>
<tr><td>Média Final</td><td>8.5</td></tr>
</tbody></table></td>
</tr>
<tr class="master">
<td data-label="Código: ">3876</td>
<td data-label="Disciplina: ">NOVA DISCIPLINA EM CURSO</td>
<td data-label="Situação: ">Matriculado</td>
<td data-label="Faltas: "><div>0</div></td>
</tr>
<tr class="detail">
<td colspan="3"></td>
<td><table><tbody>
<tr><td>Avaliação 1-1</td><td>7.0</td></tr>
</tbody></table></td>
</tr>
</tbody>
</table>
"""


def _resp(text: str, url: str) -> _FakeResponse:
    return _FakeResponse(text, url=url)


class NotesParserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = FIXTURE.read_text(encoding="utf-8")

    def test_notes_rows_keep_status_and_notes_source(self) -> None:
        subjects = SubjectGradeParser.parse(self.html, year=2026)
        by_name = {subject.name: subject for subject in subjects}

        poo = by_name["PROGRAMAÇÃO ORIENTADA A OBJETOS"]
        self.assertEqual(poo.code, "12027")
        self.assertEqual(poo.status, "Aprovado")
        self.assertEqual(poo.final_grade, Decimal("8.5"))
        self.assertEqual(poo.grade_source, "notes")
        self.assertEqual(poo.year, 2026)

    def test_nota_final_ignored_while_matriculado(self) -> None:
        subjects = SubjectGradeParser.parse(self.html, year=2026)
        psychology = {
            subject.name: subject for subject in subjects
        }["PSICOLOGIA NO CONTEXTO DO TRABALHO"]

        self.assertEqual(psychology.status, "Matriculado")
        self.assertEqual(psychology.evaluations["Nota final"], "10.0")
        self.assertIsNone(psychology.final_grade)

    def test_media_final_precedes_nota_final(self) -> None:
        subject = SubjectGrade(
            name="Completed",
            evaluations={"Nota final": "7.0", "Média Final": "9.0"},
            status="Aprovado",
        )
        self.assertEqual(subject.final_grade, Decimal("9.0"))

    def test_nota_final_used_when_completed_without_media_final(self) -> None:
        subject = SubjectGrade(
            name="Completed",
            evaluations={"Nota final": "9,5"},
            status="Aprovado",
        )
        self.assertEqual(subject.final_grade, Decimal("9.5"))

    def test_taken_at_uem_excludes_clearly_transferred_status(self) -> None:
        transferred = SubjectGrade(name="Transferred", status="Dispensado")
        self.assertFalse(transferred.taken_at_uem)
        self.assertTrue(transferred.is_completed)

        regular = SubjectGrade(name="Regular", status="Aprovado")
        self.assertTrue(regular.taken_at_uem)

        unknown = SubjectGrade(name="Unknown")
        self.assertTrue(unknown.taken_at_uem)
        self.assertFalse(unknown.is_completed)

    def test_legacy_grade_and_absence_parsers_still_work(self) -> None:
        grades = GradeParser.parse(self.html)
        self.assertEqual(grades["DIN NA COMUNIDADE"]["Avaliação 1-1"], "9.0")

        absences = AbsenceParser.parse(self.html)
        self.assertEqual(
            absences["ANÁLISE DE SISTEMAS DE SOFTWARE"]["codigo"], "12032"
        )
        self.assertEqual(absences["DIN NA COMUNIDADE"]["faltas"], "6")

    def test_grade_report_fragment_recognition(self) -> None:
        self.assertTrue(has_grade_report_fragment(self.html))
        self.assertTrue(has_grade_report_fragment(NOTES_HTML))
        self.assertTrue(
            has_grade_report_fragment(
                '<table class="masterDetail"><tbody></tbody></table>'
            )
        )
        self.assertFalse(
            has_grade_report_fragment("<html>Unexpected page</html>")
        )


class TranscriptParserTests(unittest.TestCase):
    def test_parses_wrapper_and_multiple_series_tables(self) -> None:
        history = parse_transcript(TRANSCRIPT_HTML, current_year=2026)
        self.assertIsNotNone(history)
        assert history is not None

        self.assertEqual(history.current_year, 2026)
        self.assertEqual(history.course, "2012-MATEMATICA")
        self.assertTrue(history.summary_complete)
        self.assertEqual(history.failed_years, [])
        self.assertEqual(history.curriculum_total, 6)  # Count the series, not hours.
        self.assertEqual(set(history.by_year), {2012, 2013})

        codes_2012 = {subject.code for subject in history.by_year[2012]}
        codes_2013 = {subject.code for subject in history.by_year[2013]}
        self.assertEqual(codes_2012, {"3874"})
        self.assertEqual(codes_2013, {"3875", "4989"})

        unassigned_codes = {
            subject.code for subject in history.unassigned
        }
        self.assertEqual(unassigned_codes, {"3870", "3872", "9000"})
        # A blank year must never become a fake year group.
        self.assertNotIn(0, history.by_year)
        self.assertNotIn(None, history.by_year)

    def test_subject_fields_and_unassigned_approved_credit(self) -> None:
        history = parse_transcript(TRANSCRIPT_HTML, current_year=2026)
        assert history is not None

        psychology = {
            subject.code: subject for subject in history.by_year[2012]
        }["3874"]
        self.assertEqual(psychology.name, "PSICOLOGIA DA EDUCAÇÃO A")
        self.assertEqual(psychology.workload, 68)
        self.assertEqual(psychology.final_grade, Decimal("8.0"))
        self.assertEqual(psychology.status, "APROVADO")
        self.assertEqual(psychology.grade_source, "transcript")

        approved_without_year = {
            subject.code: subject for subject in history.unassigned
        }["9000"]
        self.assertIsNone(approved_without_year.year)
        self.assertEqual(approved_without_year.final_grade, Decimal("9.0"))
        self.assertEqual(approved_without_year.status, "APROVADO")

    def test_explicit_required_component_total_is_used(self) -> None:
        html = TRANSCRIPT_HTML.replace(
            "Carga Horária Total do Curso: 3000 horas",
            "Total de componentes curriculares obrigatórios: 40",
        )
        history = parse_transcript(html, current_year=2026)
        assert history is not None
        self.assertEqual(history.curriculum_total, 40)

    def test_ambiguous_total_is_not_used(self) -> None:
        html = TRANSCRIPT_HTML.replace(
            "Carga Horária Total do Curso: 3000 horas",
            "Total de disciplinas: 40",
        )
        history = parse_transcript(html, current_year=2026)
        assert history is not None
        self.assertEqual(history.curriculum_total, 6)  # Ignore the ambiguous total.

    def test_no_transcript_table_returns_none(self) -> None:
        self.assertIsNone(
            parse_transcript("<html><body>Sem tabela</body></html>", 2026)
        )


class LinkAndCourseTests(unittest.TestCase):
    def test_finds_both_transcript_labels(self) -> None:
        for label in (
            "Histórico Escolar de Aluno",
            "Histórico escolar do aluno",
        ):
            html = f'<a href="/sav/consultaHistorico">{label}</a>'
            self.assertEqual(
                find_transcript_link(html, HOME_URL), TRANSCRIPT_URL
            )

    def test_finds_transcript_button_with_onclick(self) -> None:
        html = (
            '<button onclick="location.href=\'/sav/consultaHistorico\'">'
            "Histórico Escolar de Aluno</button>"
        )
        self.assertEqual(
            find_transcript_link(html, HOME_URL), TRANSCRIPT_URL
        )

    def test_ignores_document_request_links(self) -> None:
        html = (
            '<a href="/sav/solicitacao/historico">'
            "Histórico Escolar de Aluno</a>"
        )
        self.assertIsNone(find_transcript_link(html, HOME_URL))

    def test_finds_consultas_menu(self) -> None:
        html = '<a href="/sav/consultas">Consultas</a>'
        self.assertEqual(
            find_consulta_link(html, HOME_URL), f"{BASE}/consultas"
        )

    def test_multiple_unselected_courses_are_ambiguous(self) -> None:
        name, url, ambiguous = resolve_transcript_course(
            TRANSCRIPT_HTML, TRANSCRIPT_URL
        )
        self.assertEqual(name, "2012-MATEMATICA")
        self.assertEqual(url, COURSE_2012_URL)
        self.assertFalse(ambiguous)

        html = TRANSCRIPT_HTML.replace(' class="selected"', "")
        name, url, ambiguous = resolve_transcript_course(
            html, TRANSCRIPT_URL
        )
        self.assertIsNone(name)
        self.assertIsNone(url)
        self.assertTrue(ambiguous)

    def test_single_course_link_is_not_ambiguous(self) -> None:
        html = (
            '<a href="/sav/consultaHistorico?curso=2012-MATEMATICA">'
            "2012-MATEMATICA</a>"
        )
        name, url, ambiguous = resolve_transcript_course(
            html, TRANSCRIPT_URL
        )
        self.assertEqual(name, "2012-MATEMATICA")
        self.assertEqual(url, COURSE_2012_URL)
        self.assertFalse(ambiguous)

    def test_course_select_uses_selected_option(self) -> None:
        html = (
            '<select name="curso">'
            '<option value="2012">2012-MATEMATICA</option>'
            '<option value="2014" selected>2014-GEOGRAFIA</option>'
            "</select>"
        )
        name, url, ambiguous = resolve_transcript_course(
            html, TRANSCRIPT_URL
        )
        self.assertEqual(name, "2014-GEOGRAFIA")
        self.assertIsNone(url)
        self.assertFalse(ambiguous)

    def test_same_portal_url_guard(self) -> None:
        self.assertTrue(_is_same_portal_url(f"{BASE}/consultaHistorico"))
        self.assertTrue(_is_same_portal_url(f"{BASE}/"))
        self.assertFalse(_is_same_portal_url(f"{BASE}"))
        self.assertFalse(
            _is_same_portal_url("http://npd.uem.br/sav/consultaHistorico")
        )
        self.assertFalse(
            _is_same_portal_url("https://evil.example/sav/consultaHistorico")
        )
        self.assertFalse(
            _is_same_portal_url("https://npd.uem.br:8443/sav/x")
        )
        self.assertFalse(_is_same_portal_url("https://npd.uem.br/other"))


class TranscriptStudentPickerTests(unittest.TestCase):
    def test_single_picker_choice(self) -> None:
        self.assertEqual(
            resolve_transcript_student_choice(PICKER_HTML),
            ("123456", False),
        )

    def test_whitespace_and_uppercase_input_type(self) -> None:
        html = PICKER_HTML.replace(
            'type="button"', 'type="BUTTON"'
        ).replace(
            'onclick="buscaHistoricoAluno(this.id);"',
            'onclick=" buscaHistoricoAluno(this.id); "',
        )
        self.assertEqual(
            resolve_transcript_student_choice(html),
            ("123456", False),
        )

    def test_duplicate_same_id_is_not_ambiguous(self) -> None:
        html = PICKER_HTML.replace(
            "</body>",
            '<input type="button" id="123456" '
            'onclick="buscaHistoricoAluno(this.id);"></body>',
        )
        self.assertEqual(
            resolve_transcript_student_choice(html),
            ("123456", False),
        )

    def test_multiple_distinct_ids_are_ambiguous(self) -> None:
        self.assertEqual(
            resolve_transcript_student_choice(PICKER_MULTIPLE_HTML),
            (None, True),
        )

    def test_invalid_id_is_unsafe(self) -> None:
        self.assertEqual(
            resolve_transcript_student_choice(PICKER_INVALID_HTML),
            (None, True),
        )

    def test_wrong_onclick_is_not_a_picker(self) -> None:
        self.assertEqual(
            resolve_transcript_student_choice(PICKER_WRONG_ONCLICK_HTML),
            (None, False),
        )

    def test_no_picker(self) -> None:
        self.assertEqual(
            resolve_transcript_student_choice("<html></html>"),
            (None, False),
        )

    def test_valid_transcript_student_id(self) -> None:
        self.assertTrue(is_valid_transcript_student_id("123456"))
        self.assertTrue(is_valid_transcript_student_id("12+34"))
        self.assertTrue(is_valid_transcript_student_id("abc_def"))
        self.assertFalse(is_valid_transcript_student_id(""))
        self.assertFalse(is_valid_transcript_student_id("bad id"))
        self.assertFalse(is_valid_transcript_student_id("abc/def"))
        self.assertFalse(is_valid_transcript_student_id("a" * 65))


class ScraperClientHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self, session, operation):
        client = ScraperClient()
        try:
            with patch(
                "scraper.client.aiohttp.ClientSession",
                return_value=session,
            ):
                return await operation(client)
        finally:
            await client.close()

    async def test_history_uses_login_landing_without_extra_home_get(self) -> None:
        session = _FakeSession(
            responses={
                TRANSCRIPT_URL: _resp(TRANSCRIPT_HTML, TRANSCRIPT_URL)
            },
            login_text=HOME_HTML,
            login_url=HOME_URL,
        )

        history = await self._run(
            session,
            lambda client: client.fetch_academic_history("ra", "pw"),
        )

        self.assertEqual(session.get_urls, [TRANSCRIPT_URL])
        self.assertEqual(history.course, "2012-MATEMATICA")
        self.assertTrue(history.summary_complete)
        self.assertIn(2012, history.by_year)
        self.assertEqual(len(history.unassigned), 3)

    async def test_history_falls_back_to_home_when_landing_has_no_link(
        self,
    ) -> None:
        session = _FakeSession(
            responses={
                HOME_URL: _resp(HOME_HTML, HOME_URL),
                TRANSCRIPT_URL: _resp(TRANSCRIPT_HTML, TRANSCRIPT_URL),
            },
            login_text="login successful",
            login_url=LOGIN_URL,
        )

        history = await self._run(
            session,
            lambda client: client.fetch_academic_history("ra", "pw"),
        )

        self.assertEqual(session.get_urls, [HOME_URL, TRANSCRIPT_URL])
        self.assertIn(2012, history.by_year)

    async def test_history_merges_details_without_overwriting_transcript_grade(
        self,
    ) -> None:
        session = _FakeSession(
            responses={
                TRANSCRIPT_URL: _resp(TRANSCRIPT_HTML, TRANSCRIPT_URL),
                NOTES_2012_URL: _resp(NOTES_HTML, NOTES_2012_URL),
            },
            login_text=HOME_HTML,
            login_url=HOME_URL,
        )

        history = await self._run(
            session,
            lambda client: client.fetch_academic_history(
                "ra",
                "pw",
                include_details=True,
                detail_year=2012,
            ),
        )

        self.assertIn(NOTES_2012_URL, session.get_urls)
        self.assertEqual(history.failed_years, [])
        self.assertTrue(history.summary_complete)

        by_code = {
            subject.code: subject for subject in history.by_year[2012]
        }
        self.assertEqual(by_code["3874"].final_grade, Decimal("8.0"))
        self.assertEqual(
            by_code["3874"].evaluations["Média Final"], "8.5"
        )
        self.assertEqual(by_code["3874"].grade_source, "transcript")

        self.assertEqual(
            by_code["3876"].name, "NOVA DISCIPLINA EM CURSO"
        )
        self.assertEqual(by_code["3876"].grade_source, "notes")
        self.assertEqual(by_code["3876"].status, "Matriculado")
        self.assertIsNone(by_code["3876"].final_grade)

    async def test_unrecognized_detail_page_is_failed_not_empty_history(
        self,
    ) -> None:
        session = _FakeSession(
            responses={
                TRANSCRIPT_URL: _resp(TRANSCRIPT_HTML, TRANSCRIPT_URL),
                NOTES_2020_URL: _resp(
                    "<html>Unexpected 200 page</html>", NOTES_2020_URL
                ),
            },
            login_text=HOME_HTML,
            login_url=HOME_URL,
        )

        history = await self._run(
            session,
            lambda client: client.fetch_academic_history(
                "ra",
                "pw",
                include_details=True,
                detail_year=2020,
            ),
        )

        self.assertEqual(history.failed_years, [2020])
        self.assertNotIn(2020, history.by_year)
        self.assertTrue(history.summary_complete)
        self.assertIn(2012, history.by_year)

    async def test_detail_request_failure_is_reported(self) -> None:
        session = _FakeSession(
            responses={
                TRANSCRIPT_URL: _resp(TRANSCRIPT_HTML, TRANSCRIPT_URL)
            },
            errors={NOTES_2012_URL: aiohttp.ClientError("boom")},
            login_text=HOME_HTML,
            login_url=HOME_URL,
        )

        history = await self._run(
            session,
            lambda client: client.fetch_academic_history(
                "ra",
                "pw",
                include_details=True,
                detail_year=2012,
            ),
        )

        self.assertEqual(history.failed_years, [2012])
        self.assertTrue(history.summary_complete)
        self.assertIn(2012, history.by_year)

    async def test_history_requires_transcript_link(self) -> None:
        session = _FakeSession(
            responses={HOME_URL: _resp(NO_LINK_HTML, HOME_URL)},
            login_text=NO_LINK_HTML,
            login_url=HOME_URL,
        )

        with self.assertRaises(TranscriptUnavailableError):
            await self._run(
                session,
                lambda client: client.fetch_academic_history("ra", "pw"),
            )

        self.assertEqual(session.get_urls, [])

    async def test_history_rejects_ambiguous_course_links(self) -> None:
        ambiguous = TRANSCRIPT_HTML.replace(' class="selected"', "")
        session = _FakeSession(
            responses={TRANSCRIPT_URL: _resp(ambiguous, TRANSCRIPT_URL)},
            login_text=HOME_HTML,
            login_url=HOME_URL,
        )

        with self.assertRaises(AmbiguousCourseError):
            await self._run(
                session,
                lambda client: client.fetch_academic_history("ra", "pw"),
            )

    async def test_history_follows_selected_course_when_picker_has_no_table(
        self,
    ) -> None:
        session = _FakeSession(
            responses={
                TRANSCRIPT_URL: _resp(
                    COURSE_PICKER_ONLY_HTML, TRANSCRIPT_URL
                ),
                COURSE_2012_URL: _resp(TRANSCRIPT_HTML, COURSE_2012_URL),
            },
            login_text=HOME_HTML,
            login_url=HOME_URL,
        )

        history = await self._run(
            session,
            lambda client: client.fetch_academic_history("ra", "pw"),
        )

        self.assertEqual(
            session.get_urls, [TRANSCRIPT_URL, COURSE_2012_URL]
        )
        self.assertEqual(history.course, "2012-MATEMATICA")
        self.assertIn(2012, history.by_year)

    async def test_history_ignores_off_origin_transcript_link(self) -> None:
        off_origin_home = HOME_HTML.replace(
            "/sav/consultaHistorico",
            "https://evil.example/sav/consultaHistorico",
        )
        session = _FakeSession(
            responses={HOME_URL: _resp(off_origin_home, HOME_URL)},
            login_text=off_origin_home,
            login_url=HOME_URL,
        )

        with self.assertRaises(TranscriptUnavailableError):
            await self._run(
                session,
                lambda client: client.fetch_academic_history("ra", "pw"),
            )

        self.assertNotIn(
            "https://evil.example/sav/consultaHistorico",
            session.get_urls,
        )

    async def test_history_blocks_off_origin_redirect(self) -> None:
        session = _FakeSession(
            responses={
                TRANSCRIPT_URL: _FakeResponse(
                    "",
                    url=TRANSCRIPT_URL,
                    status=302,
                    headers={"Location": "https://evil.example/steal"},
                )
            },
            login_text=HOME_HTML,
            login_url=HOME_URL,
        )

        with self.assertRaises(PortalNavigationError):
            await self._run(
                session,
                lambda client: client.fetch_academic_history("ra", "pw"),
            )

        self.assertNotIn("https://evil.example/steal", session.get_urls)

    async def test_history_follows_single_picker_choice(self) -> None:
        session = _FakeSession(
            responses={
                TRANSCRIPT_URL: _resp(PICKER_HTML, TRANSCRIPT_URL),
                FRAGMENT_URL: _resp(TRANSCRIPT_HTML, FRAGMENT_URL),
            },
            login_text=HOME_HTML,
            login_url=HOME_URL,
        )

        history = await self._run(
            session,
            lambda client: client.fetch_academic_history("ra", "pw"),
        )

        self.assertEqual(
            session.get_urls, [TRANSCRIPT_URL, FRAGMENT_URL]
        )
        self.assertEqual(history.course, "2012-MATEMATICA")
        self.assertIn(2012, history.by_year)
        self.assertIn(2013, history.by_year)

    async def test_picker_choice_is_url_encoded(self) -> None:
        session = _FakeSession(
            responses={
                TRANSCRIPT_URL: _resp(
                    PICKER_ENCODED_HTML, TRANSCRIPT_URL
                ),
                FRAGMENT_ENCODED_URL: _resp(
                    TRANSCRIPT_HTML, FRAGMENT_ENCODED_URL
                ),
            },
            login_text=HOME_HTML,
            login_url=HOME_URL,
        )

        history = await self._run(
            session,
            lambda client: client.fetch_academic_history("ra", "pw"),
        )

        self.assertIn("%2B", FRAGMENT_ENCODED_URL)
        self.assertIn(FRAGMENT_ENCODED_URL, session.get_urls)
        self.assertIn(2012, history.by_year)

    async def test_history_rejects_multiple_picker_choices(self) -> None:
        session = _FakeSession(
            responses={
                TRANSCRIPT_URL: _resp(
                    PICKER_MULTIPLE_HTML, TRANSCRIPT_URL
                )
            },
            login_text=HOME_HTML,
            login_url=HOME_URL,
        )

        with self.assertRaises(AmbiguousCourseError):
            await self._run(
                session,
                lambda client: client.fetch_academic_history("ra", "pw"),
            )

        self.assertEqual(session.get_urls, [TRANSCRIPT_URL])

    async def test_history_rejects_invalid_picker_choice(self) -> None:
        session = _FakeSession(
            responses={
                TRANSCRIPT_URL: _resp(
                    PICKER_INVALID_HTML, TRANSCRIPT_URL
                )
            },
            login_text=HOME_HTML,
            login_url=HOME_URL,
        )

        with self.assertRaises(AmbiguousCourseError):
            await self._run(
                session,
                lambda client: client.fetch_academic_history("ra", "pw"),
            )

        self.assertEqual(session.get_urls, [TRANSCRIPT_URL])

    async def test_history_requires_valid_picker_onclick(self) -> None:
        session = _FakeSession(
            responses={
                TRANSCRIPT_URL: _resp(
                    PICKER_WRONG_ONCLICK_HTML, TRANSCRIPT_URL
                )
            },
            login_text=HOME_HTML,
            login_url=HOME_URL,
        )

        with self.assertRaises(TranscriptUnavailableError):
            await self._run(
                session,
                lambda client: client.fetch_academic_history("ra", "pw"),
            )

        self.assertEqual(session.get_urls, [TRANSCRIPT_URL])

    async def test_history_does_not_log_picker_id(self) -> None:
        session = _FakeSession(
            responses={
                TRANSCRIPT_URL: _resp(PICKER_HTML, TRANSCRIPT_URL),
                FRAGMENT_URL: _resp(TRANSCRIPT_HTML, FRAGMENT_URL),
            },
            login_text=HOME_HTML,
            login_url=HOME_URL,
        )

        with self.assertLogs("scraper.client", level="DEBUG") as captured:
            await self._run(
                session,
                lambda client: client.fetch_academic_history("ra", "pw"),
            )

        self.assertNotIn("123456", "\n".join(captured.output))


class ScraperClientGradeTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self, session, operation):
        client = ScraperClient()
        try:
            with patch(
                "scraper.client.aiohttp.ClientSession",
                return_value=session,
            ):
                return await operation(client)
        finally:
            await client.close()

    async def test_fetch_grades_passes_explicit_year(self) -> None:
        url = f"{BASE}/consultaNotas/notasAno?ano=2013"
        session = _FakeSession(
            responses={url: _resp(FIXTURE.read_text(encoding="utf-8"), url)},
            login_text="login successful",
            login_url=LOGIN_URL,
        )

        grades = await self._run(
            session,
            lambda client: client.fetch_grades("ra", "pw", year=2013),
        )

        self.assertIn("DIN NA COMUNIDADE", grades)
        self.assertEqual(session.get_urls[-1], url)

    async def test_fetch_grades_defaults_to_current_year(self) -> None:
        current = datetime.now().year
        url = f"{BASE}/consultaNotas/notasAno?ano={current}"
        session = _FakeSession(
            responses={url: _resp(FIXTURE.read_text(encoding="utf-8"), url)},
            login_text="login successful",
            login_url=LOGIN_URL,
        )

        grades = await self._run(
            session,
            lambda client: client.fetch_grades("ra", "pw"),
        )

        self.assertIn("DIN NA COMUNIDADE", grades)
        self.assertEqual(session.get_urls[-1], url)

    async def test_fetch_absences_joins_the_schedule_by_code_and_omits_conflicting_limits(self):
        notes_url = f"{BASE}/consultaNotas/notasAno?ano={datetime.now().year}"
        schedule_url = f"{BASE}/horarioDeAula/index"
        schedule = """<table>
          <tr><td data-label="Código: ">12032</td><td data-label="Máx. Faltas: ">8</td></tr>
          <tr><td data-label="Código: ">12028</td><td data-label="Máx. Faltas: ">17</td></tr>
          <tr><td data-label="Código: ">12028</td><td data-label="Máx. Faltas: ">34</td></tr>
        </table>"""
        session = _FakeSession(responses={
            notes_url: _resp(FIXTURE.read_text(encoding="utf-8"), notes_url),
            schedule_url: _resp(schedule, schedule_url),
        })

        absences = await self._run(session, lambda client: client.fetch_absences("ra", "pw"))

        by_code = {data["codigo"]: data for data in absences.values()}
        self.assertEqual(by_code["12032"]["max_faltas"], "8")
        self.assertNotIn("max_faltas", by_code["12028"])
        self.assertEqual(session.get_urls, [notes_url, schedule_url])


class _RecordingScraper:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def fetch_grades(
        self, ra: str, password: str, year: Optional[int] = None
    ) -> dict[str, dict[str, str]]:
        self.calls.append(("fetch_grades", ra, password, year))
        return {"Existing": {"Exam": "8.0"}}

    async def fetch_academic_history(
        self,
        ra: str,
        password: str,
        *,
        detail_year: Optional[int] = None,
        include_details: bool = False,
    ) -> AcademicHistory:
        self.calls.append(
            (
                "fetch_academic_history",
                ra,
                password,
                detail_year,
                include_details,
            )
        )
        return AcademicHistory(by_year={}, current_year=2026)


class _MonitorUser:
    ra = "ra-monitor"
    encrypted_password = "encrypted"

    def get_grades(self) -> dict[str, dict[str, str]]:
        return {"Existing": {"Exam": "8.0"}}


class _MonitorDatabase:
    def __init__(self) -> None:
        self.updated = None

    async def get_user(self, telegram_id: int) -> _MonitorUser:
        return _MonitorUser()

    async def update_grades(
        self, telegram_id: int, grades: dict[str, dict[str, str]]
    ) -> None:
        self.updated = grades


class _MonitorCrypto:
    def decrypt(self, encrypted_password: str) -> str:
        return "pw"


class GradeServiceContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_grades_delegates_with_optional_year(self) -> None:
        scraper = _RecordingScraper()
        service = GradeService(db=None, scraper=scraper, crypto=None)

        await service.fetch_grades("ra", "pw")
        await service.fetch_grades("ra", "pw", year=2013)

        self.assertEqual(
            scraper.calls,
            [
                ("fetch_grades", "ra", "pw", None),
                ("fetch_grades", "ra", "pw", 2013),
            ],
        )

    async def test_fetch_academic_history_delegates_keyword_args(self) -> None:
        scraper = _RecordingScraper()
        service = GradeService(db=None, scraper=scraper, crypto=None)

        history = await service.fetch_academic_history(
            "ra",
            "pw",
            detail_year=2013,
            include_details=True,
        )

        self.assertIsInstance(history, AcademicHistory)
        self.assertEqual(
            scraper.calls,
            [
                (
                    "fetch_academic_history",
                    "ra",
                    "pw",
                    2013,
                    True,
                )
            ],
        )

    async def test_fetch_and_compare_keeps_current_year_default(self) -> None:
        scraper = _RecordingScraper()
        db = _MonitorDatabase()
        service = GradeService(db, scraper, _MonitorCrypto())

        changed, changes = await service.fetch_and_compare(123)

        self.assertFalse(changed)
        self.assertEqual(changes, [])
        self.assertEqual(
            scraper.calls,
            [("fetch_grades", "ra-monitor", "pw", None)],
        )
        self.assertEqual(db.updated, {"Existing": {"Exam": "8.0"}})


class CurriculumSeriesTests(unittest.TestCase):
    def test_series_count_includes_future_rows_and_deduplicates_retakes(self):
        header = "<tr><th>ANO</th><th>DISCIPLINA</th><th>CH</th><th>NOTA</th><th>SITUAÇÃO</th></tr>"
        history = parse_transcript(f"""<table>
          <tr><td colspan="5">1ª série</td></tr>{header}
          <tr><td>2025</td><td>001 - Cálculo</td><td>60</td><td>3</td><td>REPROVADO</td></tr>
          <tr><td>2026</td><td>1 - Cálculo</td><td>60</td><td>9</td><td>APROVADO</td></tr>
          <tr><td colspan="5">2ª série</td></tr>{header}
          <tr><td></td><td>2 - Física</td><td>60</td><td></td><td>A CURSAR</td></tr>
        </table>""", 2026)
        self.assertEqual(history.curriculum_total, 2)
        self.assertEqual(history.unassigned[0].curricular_series, 2)


if __name__ == "__main__":
    unittest.main()
