"""DailyQueryQuotaRepository.check_and_increment_key_with_remaining tests (no Docker).

Locks the soft-warning count contract: the method calls the atomic _increment
primitive exactly ONCE and derives (within, remaining) from the post-increment
count, so the tool path can nudge on the last keyless query without a second
increment (double-count guard).
"""

import os

os.environ.setdefault("RAG_API_KEY_PEPPER", "test-pepper-do-not-use-in-prod")


from rag.quota.daily_quota import DailyQueryQuotaRepository

_KEY = "anon:remaining"


class _InMemoryQuotaRepo(DailyQueryQuotaRepository):
    """Overrides only _increment with an in-memory per-key counter (no Mongo).

    Exercises the real check_and_increment_key_with_remaining logic against a
    deterministic counter so the (within, remaining) contract is testable
    without Docker.
    """

    def __init__(self) -> None:  # noqa: D401 - deliberately skip BaseRepository/Mongo init
        self._counts: dict[str, int] = {}
        self.increment_calls: list[str] = []

    async def _increment(self, key_id: str, *, day: str) -> int:
        self.increment_calls.append(key_id)
        self._counts[key_id] = self._counts.get(key_id, 0) + 1
        return self._counts[key_id]


class TestCheckAndIncrementKeyWithRemaining:
    async def test_returns_within_and_remaining_countdown(self):
        repo = _InMemoryQuotaRepo()
        assert await repo.check_and_increment_key_with_remaining(_KEY, limit=3) == (True, 2)
        assert await repo.check_and_increment_key_with_remaining(_KEY, limit=3) == (True, 1)
        assert await repo.check_and_increment_key_with_remaining(_KEY, limit=3) == (True, 0)
        # The (limit+1)th caller is over the cap; remaining clamps at 0.
        assert await repo.check_and_increment_key_with_remaining(_KEY, limit=3) == (False, 0)

    async def test_increments_exactly_once_per_call(self):
        repo = _InMemoryQuotaRepo()
        await repo.check_and_increment_key_with_remaining(_KEY, limit=3)
        # Double-count guard: a single atomic bump per admission, never two.
        assert repo.increment_calls == [_KEY]
