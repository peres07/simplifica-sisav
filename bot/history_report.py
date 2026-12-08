"""Plain-text formatting for the SISAV academic history report.

``/historico`` groups transcript rows into concluded (including completed
failures, aproveitamentos and other bare credits), in-progress, upcoming and
an optional "Outras situações" bucket for cancelled/unknown statuses.
:func:`history_rows` exposes the same classification as a header plus data
rows so callers can reuse it for exports (CSV, spreadsheets, ...) without
re-implementing the rules used by :func:`format_history`.
"""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from unicodedata import combining, normalize

from scraper.parser import AcademicHistory, SubjectGrade
from services.notification import split_message

SECTION_CONCLUDED = "Concluídas"
SECTION_ONGOING = "Cursando"
SECTION_UPCOMING = "Próximas"
SECTION_OTHER = "Outras situações"

HISTORY_HEADER = [
    "Seção",
    "Ano",
    "Série",
    "Código",
    "Disciplina",
    "Nota",
    "Situação",
    "Avaliações",
]

_SECTION_ORDER = {
    SECTION_CONCLUDED: 0,
    SECTION_ONGOING: 1,
    SECTION_UPCOMING: 2,
    SECTION_OTHER: 3,
}

_SECTION_ICONS = {
    SECTION_CONCLUDED: "✅",
    SECTION_ONGOING: "⏳",
    SECTION_UPCOMING: "📅",
    SECTION_OTHER: "📌",
}

_FUTURE_MARKER = "a cursar"
_FAILURE_MARKER = "reprov"

@dataclass(frozen=True)
class _HistoryEntry:
    section: str
    subject: SubjectGrade
    year: int | None
    series: int | None


def _status_key(status: str) -> str:
    """Normalize a portal status for case- and accent-insensitive matching."""
    decomposed = normalize("NFKD", status or "")
    without_accents = "".join(
        char for char in decomposed if not combining(char)
    )
    return without_accents.casefold().strip()


def _format_grade(grade: Decimal | None) -> str:
    if grade is None:
        return ""
    return format(grade, "f").replace(".", ",")


def _format_evaluation_value(value: str) -> str:
    """Format numeric portal values with a comma; keep other text as-is."""
    text = value.strip()
    try:
        return _format_grade(Decimal(text.replace(",", ".")))
    except (InvalidOperation, ValueError):
        return text


def _format_evaluations(evaluations: dict[str, str]) -> str:
    parts = []
    for name, value in evaluations.items():
        label = name.strip()
        formatted = _format_evaluation_value(value)
        if label and formatted:
            parts.append(f"{label}: {formatted}")
    return "; ".join(parts)


def _section_for(
    subject: SubjectGrade, year: int | None, current_year: int
) -> str:
    key = _status_key(subject.status)
    if _FUTURE_MARKER in key:
        return SECTION_UPCOMING
    # Any bare credit/equivalence/transfer (or dispensa) is a completed
    # component even when the status lacks a "concluído" marker.
    if not subject.taken_at_uem:
        return SECTION_CONCLUDED
    if subject.is_completed:
        return SECTION_CONCLUDED
    if subject.is_in_progress:
        return SECTION_ONGOING
    if not key:
        # No status: only a current annual row is safe to treat as active.
        if year is not None and year == current_year:
            return SECTION_ONGOING
        return SECTION_OTHER
    # Clearly cancelled/locked/unknown statuses must not be called active.
    return SECTION_OTHER


def _sort_key(entry: _HistoryEntry) -> tuple[int, int, int, str, str]:
    year = entry.year or 0
    series = entry.series if entry.series is not None else 999
    subject = entry.subject
    return (
        _SECTION_ORDER[entry.section],
        -year,
        series,
        subject.code or "",
        _status_key(subject.name),
    )


def _iter_entries(history: AcademicHistory) -> list[_HistoryEntry]:
    """Classify every subject exactly once and return them in report order."""
    entries: list[_HistoryEntry] = []
    seen: set[int] = set()

    def add(subject: SubjectGrade, fallback_year: int | None) -> None:
        identity = id(subject)
        if identity in seen:
            return
        seen.add(identity)
        year = (
            subject.year if subject.year is not None else fallback_year
        )
        entries.append(
            _HistoryEntry(
                section=_section_for(subject, year, history.current_year),
                subject=subject,
                year=year,
                series=subject.curricular_series,
            )
        )

    for year, subjects in history.by_year.items():
        for subject in subjects:
            add(subject, year)
    for subject in history.unassigned:
        add(subject, None)

    entries.sort(key=_sort_key)
    return entries


def _display_status(subject: SubjectGrade) -> str:
    status = (subject.status or "").strip()
    if not status:
        return ""
    if not subject.taken_at_uem:
        return f"{status} (aproveitamento)"
    if _FAILURE_MARKER in _status_key(status):
        return f"⚠️ {status}"
    return status


def _subject_line(entry: _HistoryEntry) -> str:
    subject = entry.subject
    label = subject.name
    if subject.code:
        label = f"{subject.code} · {label}"

    parts = []
    grade = _format_grade(subject.final_grade)
    if entry.section == SECTION_CONCLUDED:
        if grade:
            parts.append(grade)
    elif entry.section in (SECTION_ONGOING, SECTION_OTHER) and grade:
        parts.append(f"Nota: {grade}")

    status = _display_status(subject)
    if status:
        parts.append(status)

    if parts:
        return f"{label} — {' · '.join(parts)}"
    return label


def _group_label(section: str, value: int | None) -> str:
    if section == SECTION_UPCOMING:
        return f"{value}ª série" if value is not None else "Série não informada"
    return str(value) if value is not None else "Ano não informado"


def _section_block(section: str, entries: list[_HistoryEntry]) -> str:
    lines = [f"{_SECTION_ICONS[section]} {section} ({len(entries)})"]
    attribute = "series" if section == SECTION_UPCOMING else "year"

    groups: dict[int | None, list[_HistoryEntry]] = {}
    for entry in entries:
        groups.setdefault(getattr(entry, attribute), []).append(entry)

    if section == SECTION_UPCOMING:
        order = sorted(groups, key=lambda value: (value is None, value or 0))
    else:
        order = sorted(
            groups, key=lambda value: (value is None, -(value or 0))
        )

    for value in order:
        lines.append(_group_label(section, value))
        for entry in groups[value]:
            lines.append(f"  {_subject_line(entry)}")
            if section == SECTION_ONGOING:
                evaluations = _format_evaluations(
                    entry.subject.evaluations
                )
                if evaluations:
                    lines.append(f"    Avaliações: {evaluations}")

    return "\n".join(lines)


def _header_block(history: AcademicHistory) -> str:
    lines = ["📚 Histórico Escolar"]
    if history.course:
        lines.append(f"🎓 {history.course}")
    lines.append(f"Ano atual: {history.current_year}")
    if history.curriculum_total:
        lines.append(f"Matriz: {history.curriculum_total} componentes")
    if not history.summary_complete:
        lines.append(
            "⚠️ Dados parciais: parte do histórico não pôde ser lida."
        )
    if history.failed_years:
        years = ", ".join(
            str(year) for year in sorted(set(history.failed_years))
        )
        lines.append(f"⚠️ Falha ao consultar detalhes de: {years}.")
    return "\n".join(lines)


def history_rows(history: AcademicHistory) -> list[list[str]]:
    """Return ``[header, *rows]`` for exports.

    Columns are ``Seção``, ``Ano``, ``Série``, ``Código``, ``Disciplina``,
    ``Nota``, ``Situação`` and ``Avaliações``.  Empty values are ``""`` so
    the output can be written directly to CSV.  Classification and ordering
    are shared with :func:`format_history`.
    """
    rows = [list(HISTORY_HEADER)]
    for entry in _iter_entries(history):
        subject = entry.subject
        rows.append(
            [
                entry.section,
                "" if entry.year is None else str(entry.year),
                "" if entry.series is None else f"{entry.series}ª",
                subject.code or "",
                subject.name,
                _format_grade(subject.final_grade),
                (subject.status or "").strip(),
                _format_evaluations(subject.evaluations),
            ]
        )
    return rows


def format_history(history: AcademicHistory) -> list[str]:
    """Render one academic history as plain-text Telegram message chunks."""
    entries = _iter_entries(history)
    blocks = [_header_block(history)]

    for section in (
        SECTION_CONCLUDED,
        SECTION_ONGOING,
        SECTION_UPCOMING,
        SECTION_OTHER,
    ):
        section_entries = [
            entry for entry in entries if entry.section == section
        ]
        if section_entries:
            blocks.append(_section_block(section, section_entries))

    if len(blocks) == 1:
        blocks.append("Nenhuma disciplina encontrada.")

    return split_message("\n\n".join(blocks), max_len=3500)
