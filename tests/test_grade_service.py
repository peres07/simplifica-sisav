import asyncio
import unittest

from services.grade_service import GradeService


class _FakeUser:
    ra = "ra-test"
    encrypted_password = "encrypted"

    def __init__(self, db: "_FakeDatabase") -> None:
        self.db = db

    def get_grades(self) -> dict[str, dict[str, str]]:
        return self.db.grades


class _FakeDatabase:
    def __init__(self) -> None:
        self.grades = {"Subject": {"Exam": "10"}}

    async def get_user(self, telegram_id: int) -> _FakeUser:
        return _FakeUser(self)

    async def update_grades(
        self, telegram_id: int, grades: dict[str, dict[str, str]]
    ) -> None:
        self.grades = grades


class _ConcurrentScraper:
    def __init__(self) -> None:
        self.active = 0
        self.max_active = 0

    async def fetch_grades(
        self, ra: str, password: str
    ) -> dict[str, dict[str, str]]:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        await asyncio.sleep(0)
        self.active -= 1
        return {"Subject": {"Exam": "10"}}


class _FakeCrypto:
    def decrypt(self, encrypted_password: str) -> str:
        return "password"


class GradeServiceConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_same_user_fetches_are_serialized(self) -> None:
        # Arrange
        scraper = _ConcurrentScraper()
        service = GradeService(_FakeDatabase(), scraper, _FakeCrypto())

        # Act
        await asyncio.gather(
            service.fetch_and_compare(123),
            service.fetch_and_compare(123),
        )

        # Assert
        self.assertEqual(scraper.max_active, 1)


if __name__ == "__main__":
    unittest.main()
