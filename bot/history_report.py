"""Format the SISAV transcript by school year for Telegram and downloads."""

from collections.abc import Iterator

from scraper.parser import AcademicHistory, SubjectGrade
from services.notification import split_message


def _history_entries(history: AcademicHistory) -> Iterator[tuple[int | None, SubjectGrade]]:
    for year in sorted(history.by_year, reverse=True):
        for subject in history.by_year[year]:
            if subject.grade_source != "notes":
                yield year, subject
    for subject in sorted(history.unassigned, key=lambda item: item.curricular_series or float("inf")):
        yield None, subject


def history_rows(history: AcademicHistory) -> list[list[str]]:
    rows = [["Ano letivo", "Série", "Código", "Disciplina", "Nota", "Situação"]]
    for year, subject in _history_entries(history):
        grade = subject.final_grade
        rows.append([
            "" if year is None else str(year),
            f"{subject.curricular_series}ª" if subject.curricular_series else "",
            subject.code or "",
            subject.name,
            format(grade, "f").replace(".", ",") if grade is not None else "",
            subject.status,
        ])
    return rows


def format_history(history: AcademicHistory) -> list[str]:
    header = ["📚 Histórico Escolar"]
    if history.course:
        header.append(f"🎓 {history.course}")
    if history.curriculum_total:
        header.append(f"Matriz: {history.curriculum_total} componentes")
    if not history.summary_complete:
        header.append("⚠️ Dados parciais: parte do histórico não pôde ser lida.")

    groups: dict[str, list[str]] = {}
    for year, series, code, name, grade, status in history_rows(history)[1:]:
        if year:
            heading = f"📅 {year}"
        else:
            heading = f"📅 Sem ano letivo · {series} série" if series else "📅 Sem ano letivo"
        title = f"{code} · {name}" if code else name
        details = " · ".join(value for value in (grade, status) if value)
        groups.setdefault(heading, []).append(f"• {title} — {details}" if details else f"• {title}")

    blocks = ["\n".join(header)]
    blocks.extend("\n".join([heading, *entries]) for heading, entries in groups.items())
    if not groups:
        blocks.append("Nenhuma disciplina encontrada.")
    return split_message("\n\n".join(blocks), max_len=3500)
