from bs4 import BeautifulSoup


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
            subject_td = master_row.find("td", {"data-label": "Disciplina: "})
            if not subject_td:
                continue

            subject_name = " ".join(subject_td.text.split()).strip()
            if not subject_name:
                continue

            subject_grades: dict[str, str] = {}

            # Walk sibling rows until the next master row
            curr_row = master_row.find_next_sibling("tr")
            while curr_row and "master" not in curr_row.get("class", []):
                if "detail" in curr_row.get("class", []):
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
                                subject_grades[eval_name] = grade_val
                curr_row = curr_row.find_next_sibling("tr")

            grades[subject_name] = subject_grades

        return grades


class AbsenceParser:
    """Parses the UEM SAV portal HTML into a structured absences dictionary.

    Extracts data from the **master rows** of the grades table
    (same HTML as GradeParser), since absences are in
    ``<td data-label="Faltas: ">`` alongside the subject info.

    Output format:
        {
            "Discipline Name": {
                "faltas": "6",
                "situacao": "Matriculado",
                "codigo": "12033"
            },
            ...
        }
    """

    @staticmethod
    def parse(html: str) -> dict[str, dict[str, str]]:
        """Extract absences from master rows of the portal grades table."""
        soup = BeautifulSoup(html, "lxml")
        absences: dict[str, dict[str, str]] = {}

        for master_row in soup.find_all("tr", class_="master"):
            subject_td = master_row.find("td", {"data-label": "Disciplina: "})
            if not subject_td:
                continue

            subject_name = " ".join(subject_td.text.split()).strip()
            if not subject_name:
                continue

            data: dict[str, str] = {}

            # Subject code
            codigo_td = master_row.find("td", {"data-label": "Código: "})
            if codigo_td:
                data["codigo"] = codigo_td.text.strip()

            # Situation (Matriculado / Aprovado / ...)
            sit_td = master_row.find("td", {"data-label": "Situação: "})
            if sit_td:
                data["situacao"] = " ".join(sit_td.text.split()).strip()

            # Absences — value is in the first child div
            falta_td = master_row.find("td", {"data-label": "Faltas: "})
            if falta_td:
                div = falta_td.find("div", recursive=False)
                if div:
                    data["faltas"] = div.text.strip()

            absences[subject_name] = data

        return absences
