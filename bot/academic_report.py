from collections.abc import Iterable
from html import escape

from services.academic_summary import GRADE_BANDS, AcademicSummary, LaureaProgress, laurea_target
from services.notification import split_message


def format_notes(year: int, grades: Iterable[tuple[str, dict[str, str]]]) -> list[str]:
    notes = [f"📋 Notas de {year}"]
    for name, evaluations in grades:
        lines = [f"  ▪️ {key}: {value}" for key, value in evaluations.items()]
        if not lines:
            lines.append("  ▪️ Nenhuma nota registrada.")
        notes.append("\n".join([f"📚 {name}", *lines]))
    if len(notes) == 1:
        notes.append("Nenhuma disciplina encontrada.")
    return split_message("\n\n".join(notes), max_len=3500)


def format_final_grades(distribution: AcademicSummary) -> list[str]:
    if not distribution.final_grades:
        return []

    lines = ["📚 Notas finais por matéria"]
    for name, grade in sorted(distribution.final_grades, key=lambda item: item[0].casefold()):
        value = format(grade, "f").replace(".", ",")
        if "," not in value:
            value += ",0"
        lines.append(f"▪️ {name}: {value}")
    return split_message("\n".join(lines), max_len=3500)


def format_summary(
    overall: AcademicSummary | None,
    progress: LaureaProgress | None,
    curriculum_total: int | None,
    distribution: AcademicSummary | None = None,
) -> str:
    lines = []
    if distribution is not None:
        lines.append("<b>Matérias por faixa de nota</b>")
        rows = [f"{'Nota final':<16}{'Matérias':>8}"]
        rows.extend(
            f"{label:<16}{count:>8}"
            for label, count in zip(GRADE_BANDS, distribution.bands)
        )
        rows.append(f"{'Total':<16}{distribution.graded_count:>8}")
        table = "\n".join(rows)
        lines.append(f"<pre>{escape(table)}</pre>")

    if overall is None or progress is None:
        lines.append("O histórico completo está indisponível; o IRA e a láurea não foram calculados.")
        return "\n".join(lines)

    if overall.weighted_average is not None:
        average = f"{overall.weighted_average:.2f}".replace(".", ",")
        lines.append(f"<b>IRA (todos os anos):</b> {average}")
    elif overall.missing_workloads:
        lines.append(
            "<b>IRA (todos os anos):</b> indisponível. "
            f"Sem carga horária para {overall.missing_workloads} matéria(s) com nota final."
        )
    else:
        lines.append("<b>IRA (todos os anos):</b> nenhuma nota final publicada.")

    graded = progress.high_grades + progress.other_final_grades
    if graded:
        percent = f"{progress.high_grades / graded:.1%}".replace(".", ",")
        lines.append(
            f"<b>Para a láurea:</b> {progress.high_grades} de {graded} "
            f"matérias com nota final 9,0 ou mais ({percent})."
        )
    else:
        lines.append("<b>Para a láurea:</b> nenhuma nota final publicada.")
    if progress.unconfirmed_credits:
        lines.append(
            f"{progress.unconfirmed_credits} aproveitamento(s) ou dispensa(s) sem nota da UEM "
            "confirmada ocupam parte do limite de matérias sem nota 9,0."
        )

    if curriculum_total is None:
        lines.append("Informe o total de matérias da sua matriz com /gradecurricular TOTAL.")
    elif graded + progress.unconfirmed_credits > curriculum_total:
        lines.append(
            "O total informado é menor que o de matérias com nota final ou aproveitamento. "
            "Confira sua matriz e atualize com /gradecurricular TOTAL."
        )
    else:
        target = laurea_target(curriculum_total)
        allowance = curriculum_total - target
        below_nine = progress.other_final_grades + progress.unconfirmed_credits
        lines.append(
            f"Na grade de {curriculum_total} matérias, a meta é {target} com nota 9,0 ou mais. "
            f"Até {allowance} podem ficar abaixo de 9,0."
        )
        if below_nine > allowance:
            lines.append("Ainda podem ficar abaixo de 9,0: 0. O histórico já ultrapassa o limite.")
        else:
            lines.append(f"Ainda podem ficar abaixo de 9,0: {allowance - below_nine}.")

    return "\n".join(lines)
