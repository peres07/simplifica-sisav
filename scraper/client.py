import asyncio
import logging
from datetime import datetime
from typing import Optional

import aiohttp

from config.settings import settings
from utils.proxy import ProxyManager
from .parser import AbsenceParser, GradeParser

logger = logging.getLogger(__name__)


class PortalError(Exception):
    """Generic portal communication error."""


class LoginError(PortalError):
    """Authentication failure (invalid RA/password)."""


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

    async def _fetch(
        self,
        ra: str,
        password: str,
        path: str,
        parser: type[GradeParser | AbsenceParser],
    ) -> dict[str, dict[str, str]]:
        """Shared retry logic for any portal data endpoint."""
        proxy = await self._get_proxy()
        last_error: Optional[Exception] = None

        for attempt in range(1, settings.MAX_RETRIES + 1):
            try:
                return await self._login_and_fetch(
                    ra, password, proxy, path, parser
                )
            except LoginError:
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

    async def fetch_grades(
        self, ra: str, password: str
    ) -> dict[str, dict[str, str]]:
        """Log into the portal and fetch the current grades.

        Returns a dict structured as ``{subject: {eval_name: grade}}``.
        Raises ``LoginError`` on invalid credentials and ``PortalError``
        on communication failures (after retries with exponential backoff).
        """
        return await self._fetch(
            ra, password,
            path="/consultaNotas/notasAno",
            parser=GradeParser,
        )

    async def fetch_absences(
        self, ra: str, password: str
    ) -> dict[str, dict[str, str]]:
        """Log into the portal and fetch the current absences/frequency.

        Returns a dict structured as
        ``{subject: {label: value}}`` (e.g. ``{"Faltas": "5"}``).
        Raises ``LoginError`` on invalid credentials and ``PortalError``
        on communication failures (after retries with exponential backoff).
        """
        return await self._fetch(
            ra, password,
            path="/consultaNotas/notasAno",
            parser=AbsenceParser,
        )

    async def _login_and_fetch(
        self,
        ra: str,
        password: str,
        proxy: Optional[str],
        path: str,
        parser: type[GradeParser | AbsenceParser],
    ) -> dict[str, dict[str, str]]:
        """Single attempt to log in and fetch data from the portal."""
        # The connector owns only the connection pool. Each ClientSession has
        # a private CookieJar, so concurrent students never share login state.
        async with aiohttp.ClientSession(
            connector=self._connector,
            connector_owner=False,
            timeout=aiohttp.ClientTimeout(total=settings.REQUEST_TIMEOUT),
        ) as session:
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

                if _is_login_page(login_text):
                    raise LoginError("Invalid RA or password")

            current_year = datetime.now().year
            data_url = f"{self.BASE_URL}{path}?ano={current_year}"
            async with session.get(data_url, proxy=proxy) as resp:
                resp.raise_for_status()
                html = await resp.text()

            if _is_login_page(html):
                raise LoginError(
                    "Session was not established — likely invalid credentials"
                )

            return parser.parse(html)


def _is_login_page(html: str) -> bool:
    """Heuristic check: does the HTML contain a login form?"""
    lowered = html.lower()
    return (
        "id=\"frmLogin\"".lower() in lowered
        or "class=\"frmLogin\"".lower() in lowered
        or "name=\"username\"".lower() in lowered
        or "Usuário ou senha inválidos".lower() in lowered
    )
