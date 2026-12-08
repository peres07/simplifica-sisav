import re
import unicodedata
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup


_YEAR_PATTERN = re.compile(r"(19|20)\d{2}")
_WORKLOAD_PATTERN = re.compile(r"\d+(?:[.,]\d+)?")
_COURSE_LABEL_PATTERN = re.compile(r"\d{4}\s*-\s*.+")
_DISCIPLINE_PATTERN = re.compile(r"^\s*([0-9A-Za-z]+)\s*-\s*(.+)$")
_TRANSCRIPT_STUDENT_ID_PATTERN = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._~+\-]{0,63}$"
)
_TRANSCRIPT_PICKER_ONCLICK = "buscaHistoricoAluno(this.id);"

_COMPLETED_STATUS_MARKERS = (
    "aprovad",
    "reprovad",
    "dispensad",
    "conclu",
    "cumprid",
)

# Best-effort markers for components that were not taken at UEM.  The portal
# does not expose a dedicated "taken at UEM" flag, so the Situação string is
# the only evidence available for excluding clearly transferred credit.
_TRANSFERRED_STATUS_MARKERS = (
    "dispensad",
    "aproveitamento",
    "equival",
    "transfer",
)

_TRANSCRIPT_LABELS = {
    "historico escolar de aluno",
    "historico escolar do aluno",
}

_REQUEST_OR_DOWNLOAD_MARKERS = (
    "solicit",
    "requerimento",
    "download",
    "pdf",
)


def _normalize_label(value: str) -> str:
    """Return a case- and accent-insensitive label for portal text."""
    decomposed = unicodedata.normalize("NFKD", value)
    without_accents = "".join(
        char for char in decomposed if not unicodedata.combining(char)
    )
    return without_accents.casefold().strip()


def _clean_text(element) -> str:
    return " ".join(element.get_text(" ", strip=True).split())


def _clean_string(value: object) -> str:
    return " ".join(str(value).split())


def _parse_decimal(value: Optional[str]) -> Optional[Decimal]:
    """Parse a portal grade, accepting both ``8.5`` and ``8,5``."""
    if value is None:
        return None
    try:
        return Decimal(value.strip().replace(",", "."))
    except (InvalidOperation, ValueError):
        return None


def _decimal_to_int(value: Optional[Decimal]) -> Optional[int]:
    if value is None:
        return None
    if value == value.to_integral_value():
        return int(value)
    return int(value.to_integral_value(rounding=ROUND_HALF_UP))


def _parse_workload_value(value: Optional[str]) -> Optional[int]:
    if not value:
        return None
    match = _WORKLOAD_PATTERN.search(value)
    if not match:
        return None
    return _decimal_to_int(_parse_decimal(match.group(0)))


def _find_evaluation_value(
    evaluations: dict[str, str], label: str
) -> Optional[str]:
    normalized_label = _normalize_label(label)
    for name, value in evaluations.items():
        if _normalize_label(name) == normalized_label:
            return value
    return None


def _is_completed_status(status: Optional[str]) -> bool:
    if not status:
        return False
    normalized = _normalize_label(status)
    return any(marker in normalized for marker in _COMPLETED_STATUS_MARKERS)


def _is_likely_transferred_status(status: Optional[str]) -> bool:
    if not status:
        return False
    normalized = _normalize_label(status)
    return any(
        marker in normalized for marker in _TRANSFERRED_STATUS_MARKERS
    )


def _resolve_final_grade(
    evaluations: dict[str, str], status: Optional[str]
) -> Optional[Decimal]:
    """Resolve the published final grade for a subject.

    ``Média Final`` is the official closure grade and always wins.  ``Nota
    final`` is only a fallback when the academic status proves the component
    is already completed: in-progress subjects often publish a provisional
    ``Nota final`` that must not be treated as final.
    """
    media_final = _parse_decimal(
        _find_evaluation_value(evaluations, "Média Final")
    )
    if media_final is not None:
        return media_final

    if _is_completed_status(status):
        return _parse_decimal(
            _find_evaluation_value(evaluations, "Nota final")
        )

    return None


def _parse_workload_from_row(master_row) -> Optional[int]:
    """Best-effort share of ``Carga Horária``/``CH`` from a master row."""
    for cell in master_row.find_all("td"):
        label = _normalize_label(str(cell.get("data-label", "")))
        if "carga" not in label and not label.startswith("ch"):
            continue

        container = cell.find("div", recursive=False)
        text = container.text if container else cell.text
        return _parse_workload_value(text)

    return None


def _extract_year_from_cell(value: str) -> Optional[int]:
    match = _YEAR_PATTERN.search(value)
    if not match:
        return None

    year = int(match.group(0))
    if 1900 <= year <= 2100:
        return year
    return None


@dataclass
class SubjectGrade:
    """One subject's grades and portal metadata for an academic year."""

    name: str
    evaluations: dict[str, str] = field(default_factory=dict)
    final_grade: Optional[Decimal] = None
    workload: Optional[int] = None
    code: Optional[str] = None
    status: str = ""
    year: Optional[int] = None
    grade_source: str = "unknown"
    curricular_series: int | None = None

    def __post_init__(self) -> None:
        if self.final_grade is None:
            self.final_grade = _resolve_final_grade(
                self.evaluations, self.status
            )

    @property
    def is_completed(self) -> bool:
        """True when the portal status indicates a finished component."""
        return _is_completed_status(self.status)

    @property
    def is_in_progress(self) -> bool:
        """Whether the SAV still shows an active enrollment for this subject."""
        return _normalize_label(self.status).startswith((
            "cursando", "matriculad", "em andamento", "em curso",
        ))

    @property
    def taken_at_uem(self) -> bool:
        """Best-effort art. 90 signal; excludes clearly transferred credit."""
        return not _is_likely_transferred_status(self.status)


@dataclass
class AcademicHistory:
    """Per-year academic record returned by the SISAV transcript.

    ``by_year`` contains only real transcript years.  Rows whose year cell is
    blank are kept in ``unassigned`` so they never become a fake year.
    ``summary_complete`` is False when transcript rows could not be fully
    parsed; it stays True when the transcript was fully read even if selected
    annual details failed.  ``failed_years`` lists annual detail years that
    failed (request/redirect/unrecognized report) and must not be treated as
    successful empty history.  Annual-only rows have ``grade_source="notes"``
    and transcript rows keep ``grade_source="transcript"``.
    """

    by_year: dict[int, list[SubjectGrade]]
    current_year: int
    curriculum_total: Optional[int] = None
    summary_complete: bool = True
    failed_years: list[int] = field(default_factory=list)
    unassigned: list[SubjectGrade] = field(default_factory=list)
    course: Optional[str] = None


class _PortalTable:
    """Shared helpers for the SAV master/detail grades table."""

    @staticmethod
    def subject_name(master_row) -> str:
        subject_td = master_row.find("td", {"data-label": "Disciplina: "})
        if not subject_td:
            return ""
        return " ".join(subject_td.text.split()).strip()

    @staticmethod
    def metadata(master_row) -> dict[str, str]:
        data: dict[str, str] = {}

        codigo_td = master_row.find("td", {"data-label": "Código: "})
        if codigo_td:
            data["codigo"] = codigo_td.text.strip()

        sit_td = master_row.find("td", {"data-label": "Situação: "})
        if sit_td:
            data["situacao"] = " ".join(sit_td.text.split()).strip()

        falta_td = master_row.find("td", {"data-label": "Faltas: "})
        if falta_td:
            div = falta_td.find("div", recursive=False)
            if div:
                data["faltas"] = div.text.strip()

        return data

    @staticmethod
    def evaluations(master_row) -> dict[str, str]:
        evaluations: dict[str, str] = {}

        curr_row = master_row.find_next_sibling("tr")
        while curr_row and "master" not in (curr_row.get("class") or []):
            if "detail" in (curr_row.get("class") or []):
                for grow in curr_row.find_all("tr"):
                    cols = grow.find_all("td")
                    if len(cols) >= 2:
                        eval_name = (
                            " ".join(cols[0].text.split())
                            .replace(":", "")
                            .strip()
                        )
                        grade_val = (
                            " ".join(cols[1].text.split()).strip()
                        )
                        if eval_name and grade_val:
                            evaluations[eval_name] = grade_val
            curr_row = curr_row.find_next_sibling("tr")

        return evaluations


class GradeParser:
    """Parses the UEM SAV portal HTML into a structured grades dictionary.

    Output format:
        {
            "Discipline Name": {
                "Evaluation Name": "Grade Value",
                ...
            },
            ...
        }
    """

    @staticmethod
    def parse(html: str) -> dict[str, dict[str, str]]:
        """Extract grades from the portal's HTML response.

        The portal renders grades in a table with alternating
        ``<tr class="master">`` (subject header) and
        ``<tr class="detail">`` (nested evaluation rows) elements.
        """
        soup = BeautifulSoup(html, "lxml")
        grades: dict[str, dict[str, str]] = {}

        for master_row in soup.find_all("tr", class_="master"):
            subject_name = _PortalTable.subject_name(master_row)
            if not subject_name:
                continue
            grades[subject_name] = _PortalTable.evaluations(master_row)

        return grades


class AbsenceParser:
    """Parses the UEM SAV portal HTML into a structured absences dictionary.

    Extracts data from the **master rows** of the grades table
    (same HTML as GradeParser), since absences are in
    ``<td data-label="Faltas: ">`` alongside the subject info.
    """

    @staticmethod
    def parse(html: str, schedule_html: str = "") -> dict[str, dict[str, str]]:
        """Extract absences from master rows of the portal grades table."""
        soup = BeautifulSoup(html, "lxml")
        limits = AbsenceParser._schedule_limits(schedule_html) if schedule_html else {}
        absences: dict[str, dict[str, str]] = {}

        for master_row in soup.find_all("tr", class_="master"):
            subject_name = _PortalTable.subject_name(master_row)
            if not subject_name:
                continue
            data = _PortalTable.metadata(master_row)
            limit = limits.get(data.get("codigo"))
            if limit is not None:
                data["max_faltas"] = str(limit)
            absences[subject_name] = data

        return absences

    @staticmethod
    def _schedule_limits(html: str) -> dict[str, int]:
        """Read the portal's exact limit; omit conflicting limits for one code."""
        soup = BeautifulSoup(html, "lxml")
        values: dict[str, set[int]] = {}
        for cell in soup.select('td[data-label^="Máx. Faltas"]'):
            row = cell.find_parent("tr")
            if row is None:
                continue
            code_cell = row.select_one('td[data-label^="Código:"]')
            limit = _clean_text(cell)
            if code_cell and re.fullmatch(r"[0-9]+", limit):
                code = _clean_text(code_cell)
                if code:
                    values.setdefault(code, set()).add(int(limit))
        return {code: next(iter(limits)) for code, limits in values.items() if len(limits) == 1}


class SubjectGradeParser:
    """Parses a SAV annual notes report into :class:`SubjectGrade` rows."""

    @staticmethod
    def parse(html: str, year: int) -> list[SubjectGrade]:
        soup = BeautifulSoup(html, "lxml")
        subjects: list[SubjectGrade] = []

        for master_row in soup.find_all("tr", class_="master"):
            subject_name = _PortalTable.subject_name(master_row)
            if not subject_name:
                continue

            metadata = _PortalTable.metadata(master_row)
            subjects.append(
                SubjectGrade(
                    name=subject_name,
                    evaluations=_PortalTable.evaluations(master_row),
                    workload=_parse_workload_from_row(master_row),
                    code=metadata.get("codigo"),
                    status=metadata.get("situacao", ""),
                    year=year,
                    grade_source="notes",
                )
            )

        return subjects


def has_grade_report_fragment(html: str) -> bool:
    """Return True when HTML is a recognized annual grades report.

    A recognized report either has master/detail rows or the report table
    itself (which may legitimately contain zero subjects).  Unrelated 200
    pages, redirect targets and error pages are rejected so a failed annual
    fetch is not stored as a fake empty historical year.
    """
    soup = BeautifulSoup(html, "lxml")
    if soup.find("tr", class_="master"):
        return True
    if soup.find("table", class_="masterDetail") is not None:
        return True
    if soup.find("td", {"data-label": "Disciplina: "}) is not None:
        return True

    normalized = _normalize_label(_clean_text(soup))
    return any(
        marker in normalized
        for marker in (
            "nenhuma nota",
            "nenhum registro",
            "nao ha notas",
            "sem notas",
        )
    )


# ----------------------------------------------------------------------
# Authenticated menu discovery
# ----------------------------------------------------------------------


def _extract_url_from_onclick(onclick: str) -> Optional[str]:
    patterns = (
        r"location(?:\.href)?\s*=\s*['\"]([^'\"]+)['\"]",
        r"window\.open\(\s*['\"]([^'\"]+)['\"]",
        r"['\"]([^'\"]*(?:/sav/|consulta|historico)[^'\"]*)['\"]",
    )
    for pattern in patterns:
        match = re.search(pattern, onclick, re.IGNORECASE)
        if match:
            return match.group(1)
    return None


def _navigation_targets(soup: BeautifulSoup):
    for element in soup.find_all(["a", "button", "input"]):
        if element.name == "a":
            label = _clean_text(element)
        elif element.name == "button":
            label = _clean_text(element) or _clean_string(
                element.get("value", "")
            )
        else:
            label = _clean_string(element.get("value", ""))

        if not label:
            continue

        target = element.get("href") or element.get("formaction")
        if not target and element.get("onclick"):
            target = _extract_url_from_onclick(str(element["onclick"]))

        if target:
            yield label, str(target)


def _is_request_or_download(target: str) -> bool:
    lowered = target.casefold()
    return any(marker in lowered for marker in _REQUEST_OR_DOWNLOAD_MARKERS)


def find_transcript_link(html: str, page_url: str) -> Optional[str]:
    """Find the free ``Histórico Escolar de Aluno`` menu link.

    Matches both the manual label and the observed ``do aluno`` variant.
    Request/download document endpoints are ignored.
    """
    soup = BeautifulSoup(html, "lxml")

    for label, target in _navigation_targets(soup):
        if _normalize_label(label) not in _TRANSCRIPT_LABELS:
            continue
        if _is_request_or_download(target):
            continue
        return urljoin(page_url, target)

    return None


def find_consulta_link(html: str, page_url: str) -> Optional[str]:
    """Find the top-level ``Consultas`` menu link, used for one extra hop."""
    soup = BeautifulSoup(html, "lxml")

    for label, target in _navigation_targets(soup):
        if _normalize_label(label) not in {"consulta", "consultas"}:
            continue
        if _is_request_or_download(target):
            continue
        return urljoin(page_url, target)

    return None


def _find_course_anchors(soup: BeautifulSoup) -> list:
    anchors = []
    for anchor in soup.find_all("a", href=True):
        label = _clean_text(anchor)
        if _COURSE_LABEL_PATTERN.fullmatch(label):
            anchors.append(anchor)
    return anchors


def _is_selected(element) -> bool:
    if str(element.get("aria-selected", "")).casefold() == "true":
        return True

    classes = " ".join(element.get("class", [])).casefold()
    if any(token in classes for token in ("selected", "active", "current")):
        return True

    parent = element.parent
    if parent is not None:
        parent_classes = " ".join(parent.get("class", [])).casefold()
        if any(
            token in parent_classes
            for token in ("selected", "active", "current")
        ):
            return True

    return False


def _course_select_name(soup: BeautifulSoup) -> Optional[str]:
    for select in soup.find_all("select"):
        identity = " ".join(
            str(select.get(attr, "")) for attr in ("name", "id")
        ).casefold()
        if "curso" not in identity:
            continue

        options = select.find_all("option")
        if not options:
            continue

        # A select always has an active option: its selected one, or the
        # first option as the browser default.
        selected = select.find("option", selected=True) or options[0]
        label = _clean_text(selected)
        if label:
            return label

    return None


def resolve_transcript_course(
    html: str, page_url: str
) -> tuple[Optional[str], Optional[str], bool]:
    """Return ``(course_name, course_url, ambiguous)`` for a transcript page.

    A course select is always unambiguous (selected/first option is active).
    For course links, accept only one link or exactly one active/selected
    link.  Multiple unselected links are ambiguous and must be rejected
    instead of silently taking an old course.
    """
    soup = BeautifulSoup(html, "lxml")

    select_name = _course_select_name(soup)
    if select_name is not None:
        return select_name, None, False

    anchors = _find_course_anchors(soup)
    if not anchors:
        return None, None, False

    if len(anchors) == 1:
        anchor = anchors[0]
        return _clean_text(anchor), urljoin(page_url, anchor["href"]), False

    selected = [anchor for anchor in anchors if _is_selected(anchor)]
    if len(selected) == 1:
        anchor = selected[0]
        return _clean_text(anchor), urljoin(page_url, anchor["href"]), False

    return None, None, True


def _course_name(soup: BeautifulSoup) -> Optional[str]:
    select_name = _course_select_name(soup)
    if select_name is not None:
        return select_name

    anchors = _find_course_anchors(soup)
    for anchor in anchors:
        if _is_selected(anchor):
            return _clean_text(anchor)
    if len(anchors) == 1:
        return _clean_text(anchors[0])

    return None


def is_valid_transcript_student_id(value: str) -> bool:
    """Validate the picker button ID before it becomes an AJAX query value."""
    return bool(_TRANSCRIPT_STUDENT_ID_PATTERN.fullmatch(value))


def _normalize_onclick(value: str) -> str:
    return "".join(str(value).split())


def resolve_transcript_student_choice(
    html: str,
) -> tuple[Optional[str], bool]:
    """Return ``(student_id, ambiguous)`` for the current transcript picker.

    The SISAV picker renders one ``input[type=button]`` per academic
    enrollment with ``id`` equal to the AJAX ``alunoId`` and an exact
    ``buscaHistoricoAluno(this.id);`` click handler.  A single safe choice is
    returned; missing pickers return ``(None, False)``; multiple distinct or
    unvalidated choices return ``(None, True)`` so callers never guess.
    """
    soup = BeautifulSoup(html, "lxml")
    matches = []

    for element in soup.find_all("input"):
        input_type = str(element.get("type", "")).strip().casefold()
        if input_type != "button":
            continue
        if _normalize_onclick(element.get("onclick", "")) != (
            _TRANSCRIPT_PICKER_ONCLICK
        ):
            continue
        matches.append(element)

    if not matches:
        return None, False

    raw_ids = [
        str(element.get("id", "")).strip()
        for element in matches
        if str(element.get("id", "")).strip()
    ]
    valid_ids = sorted(
        {
            value
            for value in raw_ids
            if is_valid_transcript_student_id(value)
        }
    )

    if len(valid_ids) == 1:
        only = valid_ids[0]
        if raw_ids and all(value == only for value in raw_ids):
            return only, False
        return None, True

    return None, True


# ----------------------------------------------------------------------
# Transcript parsing
# ----------------------------------------------------------------------


_CURRICULUM_TOTAL_PATTERNS = (
    re.compile(
        r"(?i)total\s+de\s+componentes\s+curriculares"
        r"(?:\s+obrigat[oó]rios)?\s*[:\-]?\s*(\d+)"
    ),
    re.compile(
        r"(?i)total\s+de\s+disciplinas\s+obrigat[oó]rias"
        r"\s*[:\-]?\s*(\d+)"
    ),
    re.compile(
        r"(?i)componentes\s+curriculares\s+obrigat[oó]rios"
        r"\s*[:\-]?\s*(\d+)"
    ),
    re.compile(
        r"(?i)disciplinas\s+obrigat[oó]rias\s*[:\-]?\s*(\d+)"
    ),
)


def _parse_curriculum_total(soup: BeautifulSoup) -> Optional[int]:
    """Return an explicit count of required curricular components only.

    A generic "Carga Horária Total do Curso" is hours, not a component count,
    and must never be used as the laurea denominator.  Likewise, no row is
    summed and ambiguous "Total" labels are ignored.
    """
    for element in soup.find_all(
        ["td", "th", "div", "span", "p", "strong", "b", "label"]
    ):
        line = _clean_text(element)
        if not line:
            continue
        for pattern in _CURRICULUM_TOTAL_PATTERNS:
            match = pattern.search(line)
            if match:
                return int(match.group(1))

    return None


def _split_discipline(value: str) -> tuple[Optional[str], str]:
    match = _DISCIPLINE_PATTERN.match(value)
    if not match:
        return None, value
    return match.group(1), match.group(2).strip()


def _direct_table_rows(table) -> list:
    """Rows owned by this table, excluding rows inside nested tables."""
    return [
        row
        for row in table.find_all("tr")
        if row.find_parent("table") is table
    ]


def _transcript_header_indices(table) -> tuple[Optional[int], dict[str, int]]:
    for row_index, row in enumerate(_direct_table_rows(table)):
        cells = row.find_all(["th", "td"], recursive=False)
        labels = [_normalize_label(_clean_text(cell)) for cell in cells]

        if not (
            "ano" in labels
            and "disciplina" in labels
            and "nota" in labels
            and "situacao" in labels
        ):
            continue

        indices: dict[str, int] = {}
        for index, label in enumerate(labels):
            if label == "ano":
                indices["year"] = index
            elif label == "disciplina":
                indices["discipline"] = index
            elif label in {"ch", "carga horaria"}:
                indices["workload"] = index
            elif label == "nota":
                indices["grade"] = index
            elif label == "situacao":
                indices["status"] = index

        return row_index, indices

    return None, {}


def _parse_transcript_rows(
    table,
    header_index: int,
    indices: dict[str, int],
    by_year: dict[int, list[SubjectGrade]],
    unassigned: list[SubjectGrade],
) -> bool:
    """Parse one transcript table; return True if any row was malformed."""
    max_index = max(indices.values())
    incomplete = False
    rows = _direct_table_rows(table)
    series = None

    for row_index, row in enumerate(rows):
        row_text = _clean_text(row)
        row_label = _normalize_label(row_text)
        if row_label in {"", "-", "---"}:
            continue

        cells = row.find_all(["th", "td"], recursive=False)
        cell_texts = [_clean_text(cell) for cell in cells]
        cell_labels = [_normalize_label(text) for text in cell_texts]
        non_empty_texts = [text for text in cell_texts if text]
        if len(non_empty_texts) == 1:
            heading = re.fullmatch(
                r"(\d+)\s*[ªºa.]?\s*serie", _normalize_label(non_empty_texts[0])
            )
            if heading:
                series = int(heading[1])
                continue
        if row_index <= header_index:
            continue

        # Skip an exact repeated header before touching the year cell; an
        # "ANO" value would otherwise be mistaken for a malformed year.
        if all(
            label in cell_labels
            for label in ("ano", "disciplina", "nota", "situacao")
        ):
            continue

        # Series separators and explicit total rows are not data failures,
        # even when the separator spans every column.
        if (
            non_empty_texts
            and "serie" in _normalize_label(non_empty_texts[0])
            and len(non_empty_texts) <= 1
        ):
            continue
        if row_label.startswith("total") or "total geral" in row_label:
            continue

        if len(cells) <= max_index:
            incomplete = True
            continue

        discipline_text = _clean_text(cells[indices["discipline"]])
        if _normalize_label(discipline_text) == "disciplina":
            continue
        if (
            "serie" in _normalize_label(discipline_text)
            and re.match(r"^\d", discipline_text)
        ):
            continue

        year_text = _clean_text(cells[indices["year"]])
        year = _extract_year_from_cell(year_text)
        if (
            year_text
            and year is None
            and _normalize_label(year_text) not in {"a cursar", "-", "---"}
        ):
            incomplete = True

        if not discipline_text:
            incomplete = True
            continue

        code, name = _split_discipline(discipline_text)
        if not name:
            incomplete = True
            continue

        workload = None
        if "workload" in indices:
            workload = _parse_workload_value(
                _clean_text(cells[indices["workload"]])
            )

        # Non-numeric grade codes are legitimate portal values; they must
        # not be mistaken for a malformed transcript or a completed grade.
        grade_text = _clean_text(cells[indices["grade"]])
        grade = _parse_decimal(grade_text)
        status = _clean_text(cells[indices["status"]])

        subject = SubjectGrade(
            name=name,
            final_grade=grade,
            workload=workload,
            code=code,
            status=status,
            year=year,
            grade_source="transcript",
            curricular_series=series,
        )

        if year is None:
            unassigned.append(subject)
        else:
            by_year.setdefault(year, []).append(subject)

    return incomplete


def _find_transcript_tables(soup: BeautifulSoup) -> list:
    """Return tables whose own direct header row is a transcript header.

    This deliberately ignores layout wrappers whose nested text happens to
    mention the header labels.  Multiple series tables are all returned.
    """
    tables = []
    for table in soup.find_all("table"):
        header_index, indices = _transcript_header_indices(table)
        if header_index is None:
            continue
        required = ("year", "discipline", "grade", "status")
        if any(key not in indices for key in required):
            continue
        tables.append(table)
    return tables


def parse_transcript(
    html: str, current_year: int
) -> Optional[AcademicHistory]:
    """Parse the free SISAV transcript page into an :class:`AcademicHistory`.

    Multiple series tables for the selected course are merged.  Returns
    ``None`` when no table has a direct transcript header so the caller can
    try the course link or fail with a clear error.
    """
    soup = BeautifulSoup(html, "lxml")
    tables = _find_transcript_tables(soup)
    if not tables:
        return None

    by_year: dict[int, list[SubjectGrade]] = {}
    unassigned: list[SubjectGrade] = []
    incomplete = False

    for table in tables:
        header_index, indices = _transcript_header_indices(table)
        if header_index is None:
            continue
        incomplete = (
            _parse_transcript_rows(
                table, header_index, indices, by_year, unassigned
            )
            or incomplete
        )

    curriculum_total = _parse_curriculum_total(soup)
    subjects = [*unassigned, *(subject for group in by_year.values() for subject in group)]
    if curriculum_total is None and not incomplete and subjects and all(
        subject.curricular_series and subject.code for subject in subjects
    ):
        series = {subject.curricular_series for subject in subjects}
        if series == set(range(1, len(series) + 1)):
            curriculum_total = len({subject.code.lstrip("0") or "0" for subject in subjects})

    return AcademicHistory(
        by_year=by_year,
        current_year=current_year,
        curriculum_total=curriculum_total,
        summary_complete=not incomplete,
        unassigned=unassigned,
        course=_course_name(soup),
    )
