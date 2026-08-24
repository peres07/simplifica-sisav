import asyncio
import unittest
from unittest.mock import patch

from scraper.client import ScraperClient


class _LoginBarrier:
    def __init__(self, parties: int) -> None:
        self.parties = parties
        self.arrivals = 0
        self.ready = asyncio.Event()

    async def wait(self) -> None:
        self.arrivals += 1
        if self.arrivals == self.parties:
            self.ready.set()
        await self.ready.wait()


class _FakeResponse:
    def __init__(self, text: str, barrier: _LoginBarrier | None = None) -> None:
        self._text = text
        self._barrier = barrier

    async def __aenter__(self):
        if self._barrier is not None:
            await self._barrier.wait()
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    async def text(self) -> str:
        return self._text


class _FakeSession:
    instances: list["_FakeSession"] = []
    barrier = _LoginBarrier(2)

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        self.ra = ""
        self.instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        return None

    def post(self, url: str, data: dict[str, str], proxy=None) -> _FakeResponse:
        self.ra = data["username"]
        return _FakeResponse("login successful", self.barrier)

    def get(self, url: str, proxy=None) -> _FakeResponse:
        return _FakeResponse(self.ra)


class _OwnerParser:
    @staticmethod
    def parse(html: str) -> dict[str, dict[str, str]]:
        return {"owner": {"ra": html}}


class ScraperClientIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_logins_use_isolated_sessions(self) -> None:
        # Arrange
        _FakeSession.instances = []
        _FakeSession.barrier = _LoginBarrier(2)
        client = ScraperClient()

        try:
            # Act
            with patch("scraper.client.aiohttp.ClientSession", _FakeSession):
                first, second = await asyncio.gather(
                    client._login_and_fetch(
                        "ra-first", "password", None, "/grades", _OwnerParser
                    ),
                    client._login_and_fetch(
                        "ra-second", "password", None, "/grades", _OwnerParser
                    ),
                )

            # Assert
            self.assertEqual(first["owner"]["ra"], "ra-first")
            self.assertEqual(second["owner"]["ra"], "ra-second")
            self.assertEqual(len(_FakeSession.instances), 2)
            self.assertTrue(
                all(
                    session.kwargs["connector_owner"] is False
                    for session in _FakeSession.instances
                )
            )
        finally:
            await client.close()


if __name__ == "__main__":
    unittest.main()
