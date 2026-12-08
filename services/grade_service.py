import asyncio
import logging
from typing import Optional

from database.repository import Database
from scraper.client import ScraperClient
from scraper.parser import AcademicHistory
from utils.cryptography import CryptoService

logger = logging.getLogger(__name__)


class GradeService:
    """Business logic for grade fetching, comparison, and change detection."""

    def __init__(
        self,
        db: Database,
        scraper: ScraperClient,
        crypto: CryptoService,
    ) -> None:
        self.db = db
        self.scraper = scraper
        self.crypto = crypto
        self._user_locks: dict[int, asyncio.Lock] = {}

    async def fetch_grades(
        self, ra: str, password: str, year: Optional[int] = None
    ) -> dict[str, dict[str, str]]:
        """Fetch notes for one year (``None`` keeps the current-year default)."""
        if year is None:
            return await self.scraper.fetch_grades(ra, password)
        return await self.scraper.fetch_grades(ra, password, year=year)

    async def fetch_academic_history(
        self,
        ra: str,
        password: str,
        *,
        detail_year: Optional[int] = None,
        include_details: bool = False,
    ) -> AcademicHistory:
        """Fetch the all-years transcript, optionally merging one year of notes."""
        return await self.scraper.fetch_academic_history(
            ra,
            password,
            detail_year=detail_year,
            include_details=include_details,
        )

    async def fetch_and_compare(
        self, telegram_id: int
    ) -> tuple[bool, Optional[list[str]]]:
        """Fetch current grades and compare with stored snapshot.

        Returns:
            (changed, changes_list):
                changed — True if any difference was found
                changes_list — human-readable list of changes, or None
        """
        # A command and a scheduled job may run for the same user at once.
        # Serialize the complete fetch/compare/store cycle to avoid duplicate
        # comparisons and notifications from an outdated snapshot.
        lock = self._user_locks.setdefault(telegram_id, asyncio.Lock())
        async with lock:
            return await self._fetch_and_compare_unlocked(telegram_id)

    async def _fetch_and_compare_unlocked(
        self, telegram_id: int
    ) -> tuple[bool, Optional[list[str]]]:
        """Run one fetch/compare/store cycle while holding the user lock."""
        user = await self.db.get_user(telegram_id)
        if user is None:
            return False, None

        password = self.crypto.decrypt(user.encrypted_password)
        current_grades = await self.scraper.fetch_grades(user.ra, password)

        old_grades = user.get_grades()
        is_first_sync = not old_grades

        changes = self._detect_changes(old_grades, current_grades)
        changed = bool(changes) or (current_grades != old_grades)

        # Persist the new snapshot
        await self.db.update_grades(telegram_id, current_grades)

        # Suppress notification on first sync — the user just registered,
        # reporting all grades as "new" is noise, not a real change.
        if is_first_sync:
            return False, None

        return changed, changes

    @staticmethod
    def _detect_changes(
        old: dict[str, dict[str, str]],
        new: dict[str, dict[str, str]],
    ) -> list[str]:
        """Compare old and new grade dicts, producing human-readable diffs.

        Detects:
        - New subjects
        - Removed subjects
        - New evaluations in existing subjects
        - Removed evaluations
        - Changed grade values
        """
        changes: list[str] = []
        all_subjects = set(old.keys()) | set(new.keys())

        for subject in sorted(all_subjects):
            old_evals = old.get(subject, {})
            new_evals = new.get(subject, {})

            if subject not in old:
                # Entirely new subject
                for eval_name, grade_val in new_evals.items():
                    changes.append(
                        f"📚 *{subject}*\n🆕 Nova: *{eval_name}*: {grade_val}"
                    )
            elif subject not in new:
                changes.append(f"📚 *{subject}*\n🗑️ Disciplina removida")
            else:
                # Compare evaluations within the subject
                all_evals = set(old_evals.keys()) | set(new_evals.keys())
                for eval_name in sorted(all_evals):
                    if eval_name not in old_evals:
                        changes.append(
                            f"📚 *{subject}*\n🆕 Nova: *{eval_name}*: "
                            f"{new_evals[eval_name]}"
                        )
                    elif eval_name not in new_evals:
                        changes.append(
                            f"📚 *{subject}*\n🗑️ Removida: *{eval_name}*"
                        )
                    elif old_evals[eval_name] != new_evals[eval_name]:
                        changes.append(
                            f"📚 *{subject}*\n✏️ *{eval_name}*: "
                            f"{old_evals[eval_name]} \u2192 {new_evals[eval_name]}"
                        )

        return changes
