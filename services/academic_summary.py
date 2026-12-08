from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable, Protocol, TypeGuard


class FinalGrade(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def code(self) -> str | None: ...

    @property
    def taken_at_uem(self) -> bool: ...

    @property
    def final_grade(self) -> Decimal | None: ...

    @property
    def workload(self) -> int | None: ...


GRADE_BANDS = (
    "Abaixo de 6,0",
    "6,0 a 6,9",
    "7,0 a 7,9",
    "8,0 a 8,9",
    "9,0 a 9,9",
    "10,0",
)


@dataclass(frozen=True)
class AcademicSummary:
    bands: tuple[int, ...]
    weighted_average: Decimal | None
    missing_workloads: int
    final_grades: tuple[tuple[str, Decimal], ...]

    @property
    def graded_count(self) -> int:
        return sum(self.bands)


@dataclass(frozen=True)
class LaureaProgress:
    high_grades: int
    other_final_grades: int
    unconfirmed_credits: int


def summarize(grades: Iterable[FinalGrade]) -> AcademicSummary:
    """Weight every graded enrollment and group the latest grade per component."""
    latest_grades: dict[str, tuple[str, Decimal]] = {}
    weighted_sum = Decimal(0)
    total_hours = missing_workloads = 0

    for subject in grades:
        grade = subject.final_grade
        if not subject.taken_at_uem or not _is_valid_grade(grade):
            continue

        latest_grades[_component_key(subject)] = (subject.name, grade)
        hours = subject.workload
        if hours is None or hours <= 0:
            missing_workloads += 1
        else:
            weighted_sum += grade * hours
            total_hours += hours

    final_grades = tuple(latest_grades.values())
    bands = [0] * len(GRADE_BANDS)
    for _, grade in final_grades:
        bands[max(0, int(grade) - 5)] += 1
    average = weighted_sum / total_hours if total_hours and not missing_workloads else None
    return AcademicSummary(tuple(bands), average, missing_workloads, final_grades)


def laurea_progress(grades: Iterable[FinalGrade]) -> LaureaProgress:
    """Count each curricular component once, considering the last recorded result.

    The iterable is ordered from the earliest to the latest school year. Credits
    are not qualifying grades when the transcript does not attest study at UEM.
    """
    outcomes: dict[str, bool | None] = {}
    for subject in grades:
        key = _component_key(subject)
        grade = subject.final_grade
        if not subject.taken_at_uem:
            outcomes[key] = None
        elif _is_valid_grade(grade):
            outcomes[key] = grade >= 9

    results = list(outcomes.values())
    return LaureaProgress(results.count(True), results.count(False), results.count(None))


def _is_valid_grade(grade: Decimal | None) -> TypeGuard[Decimal]:
    return grade is not None and grade.is_finite() and 0 <= grade <= 10


def _component_key(subject: FinalGrade) -> str:
    code = (subject.code or "").strip().casefold()
    if code:
        return (code.lstrip("0") or code) if code.isdecimal() else code
    return " ".join(subject.name.casefold().split())


def laurea_target(curriculum_total: int) -> int:
    """Minimum whole number of disciplines with final grade at least 9.0."""
    return (2 * curriculum_total + 2) // 3
