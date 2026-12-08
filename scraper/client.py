import asyncio
import logging
from datetime import datetime
from typing import Awaitable, Callable, Optional, TypeVar
from urllib.parse import urlencode, urljoin, urlsplit

import aiohttp

from config.settings import settings
from utils.proxy import ProxyManager
from .parser import (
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

logger = logging.getLogger(__name__)

T = TypeVar("T")

GRADES_PATH = "/consultaNotas/notasAno"


class PortalError(Exception):
    """Generic portal communication error."""


class NonRetryablePortalError(PortalError):
    """Portal error that repeated attempts cannot fix."""


class LoginError(NonRetryablePortalError):
    """Authentication failure (invalid RA/password)."""


class TranscriptUnavailableError(NonRetryablePortalError):
    """The authenticated SISAV transcript page/menu could not be read."""


class AmbiguousCourseError(NonRetryablePortalError):
    """Multiple courses are available and none is marked active/selected."""


class PortalNavigationError(NonRetryablePortalError):
    """A portal URL/redirect left the allowed SAV origin."""


class ScraperClient:
    """Async HTTP client for the UEM SAV academic portal.

    Reuses a connection pool while creating an isolated ``ClientSession``
    for each login/fetch operation. This prevents authentication cookies
    from one student being used by a concurrent request for another student.
    """

    BASE_URL = "https://npd.uem.br/sav"

    def __init__(self, proxy_manager: Optional[ProxyManager] = None) -> None:
        self.proxy_manager = proxy_manager
        self._connector = aiohttp.TCPConnector(
            limit=20,
            ttl_dns_cache=300,
            enable_cleanup_closed=True,
        )

    async def close(self) -> None:
        """Release the shared connection pool."""
        await self._connector.close()
        # Give SSL transports time to close before the event loop stops.
        await asyncio.sleep(0.25)
        logger.debug("Scraper client closed")

    # ------------------------------------------------------------------
    # Proxy helpers
    # ------------------------------------------------------------------

    async def _get_proxy(self) -> Optional[str]:
        if self.proxy_manager:
            return await self.proxy_manager.get_proxy()
        return None

    async def _handle_proxy_error(self, proxy: Optional[str]) -> None:
        if proxy and self.proxy_manager:
            await self.proxy_manager.mark_failed(proxy)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def fetch_grades(
        self, ra: str, password: str, year: Optional[int] = None
    ) -> dict[str, dict[str, str]]:
        """Log into the portal and fetch grades for one academic year.

        ``year=None`` keeps the historical default: the current year.
        Returns ``{subject: {eval_name: grade}}``; raises ``LoginError`` on
        invalid credentials and ``PortalError`` on communication failures
        after retries with exponential backoff.
        """
        return await self._fetch(
            ra,
            password,
            path=GRADES_PATH,
            parser=GradeParser,
            year=year,
        )

    async def fetch_absences(
        self, ra: str, password: str
    ) -> dict[str, dict[str, str]]:
        """Log into the portal and fetch the current absences/frequency."""
        async def operation(proxy: Optional[str]) -> dict[str, dict[str, str]]:
            async with self._create_session() as session:
                await self._login(session, ra, password, proxy)
                html, _ = await self._get_html_same_origin(session, self._grades_url(None), proxy)
                if _is_login_page(html):
                    raise LoginError("Session was not established — likely invalid credentials")

                try:
                    schedule, _ = await self._get_html_same_origin(
                        session, f"{self.BASE_URL}/horarioDeAula/index", proxy
                    )
                except (aiohttp.ClientError, asyncio.TimeoutError, PortalError):
                    logger.warning("Could not load the SISAV schedule for absence limits")
                    schedule = ""
                return AbsenceParser.parse(html, schedule)

        return await self._with_retries(ra, operation)

    async def fetch_academic_history(
        self,
        ra: str,
        password: str,
        *,
        detail_year: Optional[int] = None,
        include_details: bool = False,
    ) -> AcademicHistory:
        """Read the full transcript and optionally merge one year of notes.

        The transcript is the authoritative all-years summary (including CH
        and final grades).  ``include_details`` fetches the annual notes
        report for ``detail_year`` only (``None`` means the portal's current
        year) and merges its evaluation rows into that year.  A transcript
        that cannot be located/parsed raises ``TranscriptUnavailableError``;
        multiple unselected courses raise ``AmbiguousCourseError``.

        Annual detail failures are reported through ``failed_years`` while
        leaving the transcript summary intact.  Rows that exist only in the
        annual report keep ``grade_source == "notes"``; they are never used
        to overwrite a transcript final grade.
        """

        async def operation(proxy: Optional[str]) -> AcademicHistory:
            return await self._login_and_fetch_history(
                ra,
                password,
                proxy,
                detail_year=detail_year,
                include_details=include_details,
            )

        return await self._with_retries(ra, operation)

    # ------------------------------------------------------------------
    # Retry / session helpers
    # ------------------------------------------------------------------

    async def _with_retries(
        self,
        ra: str,
        operation: Callable[[Optional[str]], Awaitable[T]],
    ) -> T:
        proxy = await self._get_proxy()
        last_error: Optional[Exception] = None

        for attempt in range(1, settings.MAX_RETRIES + 1):
            try:
                return await operation(proxy)
            except NonRetryablePortalError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError, PortalError) as exc:
                last_error = exc
                logger.warning(
                    "Attempt %d/%d failed for RA %s: %s",
                    attempt,
                    settings.MAX_RETRIES,
                    ra,
                    str(exc),
                )
                await self._handle_proxy_error(proxy)
                proxy = await self._get_proxy()
                if attempt < settings.MAX_RETRIES:
                    wait = 2**attempt
                    logger.info("Retrying in %ds...", wait)
                    await asyncio.sleep(wait)

        raise PortalError(
            f"Failed after {settings.MAX_RETRIES} attempts. "
            f"Last error: {last_error}"
        ) from last_error

    def _create_session(self) -> aiohttp.ClientSession:
        # The connector owns only the connection pool. Each ClientSession has
        # a private CookieJar, so concurrent students never share login state.
        return aiohttp.ClientSession(
            connector=self._connector,
            connector_owner=False,
            timeout=aiohttp.ClientTimeout(total=settings.REQUEST_TIMEOUT),
        )

    def _grades_url(self, year: Optional[int]) -> str:
        target_year = year if year is not None else datetime.now().year
        return f"{self.BASE_URL}{GRADES_PATH}?ano={target_year}"

    def _transcript_fragment_url(self, student_id: str) -> str:
        if not is_valid_transcript_student_id(student_id):
            raise TranscriptUnavailableError(
                "SISAV transcript picker contained an invalid identifier"
            )
        query = urlencode({"alunoId": student_id})
        return (
            f"{self.BASE_URL}/consultaHistoricoAluno/"
            f"mostraHistoricoAluno?{query}"
        )

    async def _login(
        self,
        session: aiohttp.ClientSession,
        ra: str,
        password: str,
        proxy: Optional[str],
    ) -> tuple[str, str]:
        login_url = f"{self.BASE_URL}/auth/signIn/frmLogin"
        async with session.post(
            login_url,
            data={
                "username": ra,
                "password": password,
                "targetUri": "",
            },
            proxy=proxy,
        ) as resp:
            resp.raise_for_status()
            login_text = await resp.text()
            final_url = str(getattr(resp, "url", login_url) or login_url)

        if _is_login_page(login_text):
            raise LoginError("Invalid RA or password")

        return login_text, final_url

    async def _get_html_with_redirects(
        self,
        session: aiohttp.ClientSession,
        url: str,
        proxy: Optional[str],
    ) -> tuple[str, bool, str]:
        async with session.get(url, proxy=proxy) as resp:
            resp.raise_for_status()
            redirected = bool(getattr(resp, "history", ()))
            final_url = str(getattr(resp, "url", url) or url)
            return await resp.text(), redirected, final_url

    async def _get_html_same_origin(
        self,
        session: aiohttp.ClientSession,
        url: str,
        proxy: Optional[str],
        *,
        headers: Optional[dict[str, str]] = None,
    ) -> tuple[str, str]:
        """GET a SAV URL, following only same-origin ``/sav/`` redirects."""
        current_url = url
        if not _is_same_portal_url(current_url):
            raise PortalNavigationError("Refusing to fetch non-SAV URL")

        for _ in range(5):
            async with session.get(
                current_url,
                proxy=proxy,
                allow_redirects=False,
                headers=headers,
            ) as resp:
                status = getattr(resp, "status", 200)
                response_headers = getattr(resp, "headers", {}) or {}

                if status in (301, 302, 303, 307, 308):
                    location = response_headers.get(
                        "Location"
                    ) or response_headers.get("location")
                    if not location:
                        raise PortalNavigationError(
                            "SAV redirect had no Location header"
                        )
                    next_url = urljoin(current_url, str(location))
                    if not _is_same_portal_url(next_url):
                        raise PortalNavigationError(
                            "SAV redirect left the portal"
                        )
                    current_url = next_url
                    continue

                if status >= 400:
                    resp.raise_for_status()

                return await resp.text(), current_url

        raise PortalNavigationError("Too many SAV redirects")

    async def _get_html(
        self,
        session: aiohttp.ClientSession,
        url: str,
        proxy: Optional[str],
    ) -> str:
        html, _, _ = await self._get_html_with_redirects(
            session, url, proxy
        )
        return html

    # ------------------------------------------------------------------
    # Single-request operations
    # ------------------------------------------------------------------

    async def _fetch(
        self,
        ra: str,
        password: str,
        path: str,
        parser: type[GradeParser | AbsenceParser],
        year: Optional[int] = None,
    ) -> dict[str, dict[str, str]]:
        async def operation(proxy: Optional[str]) -> dict[str, dict[str, str]]:
            return await self._login_and_fetch(
                ra, password, proxy, path, parser, year
            )

        return await self._with_retries(ra, operation)

    async def _login_and_fetch(
        self,
        ra: str,
        password: str,
        proxy: Optional[str],
        path: str,
        parser: type[GradeParser | AbsenceParser],
        year: Optional[int] = None,
    ) -> dict[str, dict[str, str]]:
        """Single attempt to log in and fetch data from the portal."""
        async with self._create_session() as session:
            await self._login(session, ra, password, proxy)

            target_year = year if year is not None else datetime.now().year
            data_url = f"{self.BASE_URL}{path}?ano={target_year}"
            html = await self._get_html(session, data_url, proxy)

            if _is_login_page(html):
                raise LoginError(
                    "Session was not established — likely invalid credentials"
                )

            return parser.parse(html)

    # ------------------------------------------------------------------
    # Transcript / academic history
    # ------------------------------------------------------------------

    async def _discover_transcript_url(
        self,
        session: aiohttp.ClientSession,
        proxy: Optional[str],
        *,
        first_html: Optional[str] = None,
        first_url: Optional[str] = None,
    ) -> Optional[str]:
        """Follow dated, same-origin menu pages to the transcript link.

        The authenticated login landing page is checked first when available.
        Only same-origin ``/sav/`` targets are accepted; no opaque
        download/request route is guessed.
        """
        to_visit: list[tuple[Optional[str], str]] = []
        home_url = f"{self.BASE_URL}/"
        if (
            first_html
            and first_url
            and _is_same_portal_url(first_url)
        ):
            to_visit.append((first_html, first_url))
            if first_url != home_url:
                to_visit.append((None, home_url))
        else:
            to_visit.append((None, home_url))

        visited: set[str] = set()

        while to_visit and len(visited) < 4:
            html, url = to_visit.pop(0)
            if url in visited:
                continue
            visited.add(url)

            if html is None:
                html, url = await self._get_html_same_origin(
                    session, url, proxy
                )
                if _is_login_page(html):
                    raise LoginError(
                        "Session was not established — likely invalid "
                        "credentials"
                    )

            transcript_url = find_transcript_link(html, url)
            if transcript_url is not None:
                if _is_same_portal_url(transcript_url):
                    return transcript_url
                logger.warning(
                    "Ignoring non-SAV transcript link: %s", transcript_url
                )

            consulta_url = find_consulta_link(html, url)
            if (
                consulta_url is not None
                and _is_same_portal_url(consulta_url)
                and consulta_url not in visited
            ):
                to_visit.append((None, consulta_url))

        return None

    async def _login_and_fetch_history(
        self,
        ra: str,
        password: str,
        proxy: Optional[str],
        *,
        detail_year: Optional[int] = None,
        include_details: bool = False,
    ) -> AcademicHistory:
        current_year = datetime.now().year

        async with self._create_session() as session:
            login_text, landing_url = await self._login(
                session, ra, password, proxy
            )

            transcript_url = await self._discover_transcript_url(
                session,
                proxy,
                first_html=login_text,
                first_url=landing_url,
            )
            if transcript_url is None:
                raise TranscriptUnavailableError(
                    "Could not find the 'Histórico Escolar de Aluno' link "
                    "in the authenticated SISAV menu"
                )

            transcript_html, transcript_final_url = (
                await self._get_html_same_origin(
                    session, transcript_url, proxy
                )
            )
            if _is_login_page(transcript_html):
                raise LoginError(
                    "Session was not established — likely invalid credentials"
                )

            student_id, picker_ambiguous = (
                resolve_transcript_student_choice(transcript_html)
            )
            if picker_ambiguous:
                raise AmbiguousCourseError(
                    "SISAV transcript picker did not contain exactly one "
                    "safe choice; refusing to guess"
                )
            if student_id is not None:
                fragment_url = self._transcript_fragment_url(student_id)
                try:
                    transcript_html, transcript_final_url = (
                        await self._get_html_same_origin(
                            session,
                            fragment_url,
                            proxy,
                            headers={
                                "X-Requested-With": "XMLHttpRequest"
                            },
                        )
                    )
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    # Never surface the fragment URL in logs/exceptions: it
                    # contains the academic enrollment identifier.
                    raise PortalError(
                        "Failed to fetch the SISAV transcript fragment"
                    ) from None
                if _is_login_page(transcript_html):
                    raise LoginError(
                        "Session was not established — likely invalid "
                        "credentials"
                    )

            course_name, course_url, ambiguous = (
                resolve_transcript_course(
                    transcript_html, transcript_final_url
                )
            )
            if ambiguous:
                raise AmbiguousCourseError(
                    "Multiple SISAV courses are available and none is marked "
                    "active; refusing to mix courses"
                )

            history = parse_transcript(transcript_html, current_year)
            if history is not None and course_name:
                history.course = course_name

            if history is None:
                if course_url and course_url != transcript_final_url:
                    course_html, _ = await self._get_html_same_origin(
                        session, course_url, proxy
                    )
                    if _is_login_page(course_html):
                        raise LoginError(
                            "Session was not established — likely invalid "
                            "credentials"
                        )
                    history = parse_transcript(course_html, current_year)
                    if history is not None and course_name:
                        history.course = course_name

            if history is None:
                raise TranscriptUnavailableError(
                    "SISAV transcript page did not contain the expected "
                    "ANO/DISCIPLINA/CH/NOTA/SITUAÇÃO table"
                )

            if include_details:
                target_year = (
                    detail_year
                    if detail_year is not None
                    else current_year
                )
                try:
                    notes_html, _ = await self._get_html_same_origin(
                        session, self._grades_url(target_year), proxy
                    )
                    if _is_login_page(notes_html):
                        raise LoginError(
                            "Session was not established — likely invalid "
                            "credentials"
                        )
                    if not has_grade_report_fragment(notes_html):
                        logger.warning(
                            "Annual notes page for RA %s in %s was not a "
                            "recognized grade report",
                            ra,
                            target_year,
                        )
                        history.failed_years.append(target_year)
                    else:
                        notes = SubjectGradeParser.parse(
                            notes_html, target_year
                        )
                        _merge_annual_details(history, notes, target_year)
                except LoginError:
                    raise
                except (
                    aiohttp.ClientError,
                    asyncio.TimeoutError,
                    PortalError,
                ) as exc:
                    logger.warning(
                        "Could not merge annual details for RA %s in %s: %s",
                        ra,
                        target_year,
                        exc,
                    )
                    history.failed_years.append(target_year)

            return history


def _is_same_portal_url(url: str) -> bool:
    base = urlsplit(ScraperClient.BASE_URL)
    candidate = urlsplit(url)

    if candidate.scheme != base.scheme:
        return False
    if candidate.hostname != base.hostname:
        return False

    default_port = 443 if base.scheme == "https" else 80
    if (candidate.port or default_port) != (base.port or default_port):
        return False

    path = candidate.path
    return path.startswith("/sav/")


def _name_key(value: str) -> str:
    return " ".join(value.casefold().split())


def _merge_annual_details(
    history: AcademicHistory,
    notes: list[SubjectGrade],
    year: int,
) -> None:
    """Merge one year of annual notes for display only.

    Transcript rows keep their authoritative final grade/status.  Notes only
    contribute evaluation rows and fill missing CH/status.  ``note.final_grade``
    is never copied into a transcript row; annual-only rows keep
    ``grade_source == "notes"`` so callers can exclude them from IRA/láurea.
    """
    existing = history.by_year.setdefault(year, [])
    by_code = {
        subject.code: subject for subject in existing if subject.code
    }
    by_name = {_name_key(subject.name): subject for subject in existing}

    for note in notes:
        note.year = year
        target = by_code.get(note.code) if note.code else None
        if target is None:
            target = by_name.get(_name_key(note.name))

        if target is None:
            existing.append(note)
            continue

        target.evaluations = note.evaluations
        if target.workload is None and note.workload is not None:
            target.workload = note.workload
        if not target.status and note.status:
            target.status = note.status


def _is_login_page(html: str) -> bool:
    """Heuristic check: does the HTML contain a login form?"""
    lowered = html.lower()
    return (
        "id=\"frmLogin\"".lower() in lowered
        or "class=\"frmLogin\"".lower() in lowered
        or "name=\"username\"".lower() in lowered
        or "Usuário ou senha inválidos".lower() in lowered
    )
