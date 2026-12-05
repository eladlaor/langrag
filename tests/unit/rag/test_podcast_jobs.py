"""
Episode transcribe-and-ingest queue.

Transcription is the expensive step, so the queue's job is to make sure each
episode is transcribed exactly once, that a broken episode cannot cycle forever,
and that a worker killed mid-transcription does not strand its episode.

Those are the properties asserted here, against a fake collection rather than a
live database so they run anywhere.
"""

from datetime import UTC, datetime, timedelta

import pytest

from constants import COLLECTION_PODCAST_JOBS, PodcastJobStatus, PodcastStatus
from custom_types.field_keys import PodcastJobKeys as Keys
from db.repositories.podcast_jobs import PodcastJobsRepository


# ============================================================================
# FAKES
# ============================================================================


class _Result:
    def __init__(self, modified_count=1, upserted_id=None):
        self.modified_count = modified_count
        self.matched_count = modified_count
        self.upserted_id = upserted_id
        self.inserted_id = "oid"


class _FakeCollection:
    """In-memory stand-in supporting the queue's access patterns."""

    def __init__(self, docs=None):
        self.docs: list[dict] = docs or []

    def _match(self, doc, query):
        for key, condition in query.items():
            value = doc.get(key)
            if isinstance(condition, dict):
                if "$lt" in condition and not (value is not None and value < condition["$lt"]):
                    return False
                if "$in" in condition and value not in condition["$in"]:
                    return False
            elif value != condition:
                return False
        return True

    async def find_one(self, query, **kwargs):
        return next((d for d in self.docs if self._match(d, query)), None)

    async def insert_one(self, doc, **kwargs):
        self.docs.append(doc)
        return _Result()

    async def find_one_and_update(self, query, update, sort=None, return_document=None, **kwargs):
        candidates = [d for d in self.docs if self._match(d, query)]
        if sort:
            key, direction = sort[0]
            candidates.sort(key=lambda d: d.get(key) or datetime.min.replace(tzinfo=UTC), reverse=direction < 0)
        if not candidates:
            return None
        doc = candidates[0]
        doc.update(update.get("$set", {}))
        for field, delta in update.get("$inc", {}).items():
            doc[field] = doc.get(field, 0) + delta
        return doc

    async def update_one(self, query, update, upsert=False, **kwargs):
        doc = await self.find_one(query)
        if doc is None:
            return _Result(modified_count=0)
        doc.update(update.get("$set", {}))
        return _Result()

    async def update_many(self, query, update, **kwargs):
        matched = [d for d in self.docs if self._match(d, query)]
        for doc in matched:
            doc.update(update.get("$set", {}))
        return _Result(modified_count=len(matched))

    async def aggregate(self, pipeline, **kwargs):
        match = pipeline[0]["$match"]
        counts: dict[str, int] = {}
        for doc in self.docs:
            if self._match(doc, match):
                counts[doc[Keys.STATUS]] = counts.get(doc[Keys.STATUS], 0) + 1

        async def _gen():
            for status, count in counts.items():
                yield {"_id": status, "count": count}

        return _gen()


def _repo(docs=None) -> tuple[PodcastJobsRepository, _FakeCollection]:
    repo = PodcastJobsRepository.__new__(PodcastJobsRepository)
    collection = _FakeCollection(docs)
    repo.collection = collection
    repo.collection_name = COLLECTION_PODCAST_JOBS
    return repo, collection


def _job(slug="show", source_id="ep1.mp3", status=PodcastJobStatus.QUEUED, created=None, attempts=0, started=None) -> dict:
    return {
        Keys.JOB_ID: f"job-{source_id}",
        Keys.PODCAST_SLUG: slug,
        Keys.SOURCE_ID: source_id,
        Keys.STATUS: str(status),
        Keys.ATTEMPTS: attempts,
        Keys.CREATED_AT: created or datetime(2026, 3, 15, tzinfo=UTC),
        Keys.STARTED_AT: started,
    }


pytestmark = pytest.mark.asyncio


# ============================================================================
# ENQUEUE — exactly one job per episode
# ============================================================================


class TestEnqueue:
    async def test_creates_a_queued_job(self):
        repo, collection = _repo()
        job_id = await repo.enqueue("show", "ep1.mp3")

        assert job_id is not None
        assert collection.docs[0][Keys.STATUS] == str(PodcastJobStatus.QUEUED)
        assert collection.docs[0][Keys.ATTEMPTS] == 0

    async def test_duplicate_enqueue_is_a_noop(self):
        """Re-scanning a show must not transcribe the same audio twice."""
        repo, collection = _repo()
        await repo.enqueue("show", "ep1.mp3")
        second = await repo.enqueue("show", "ep1.mp3")

        assert second is None
        assert len(collection.docs) == 1

    async def test_does_not_requeue_a_completed_episode(self):
        """Already ingested is still 'do not transcribe again'."""
        repo, collection = _repo([_job(status=PodcastJobStatus.COMPLETED)])
        assert await repo.enqueue("show", "ep1.mp3") is None
        assert len(collection.docs) == 1

    async def test_same_filename_in_different_shows_is_distinct(self):
        repo, collection = _repo()
        await repo.enqueue("show-a", "ep1.mp3")
        await repo.enqueue("show-b", "ep1.mp3")

        assert len(collection.docs) == 2


# ============================================================================
# CLAIM — atomic, oldest first
# ============================================================================


class TestClaimNext:
    async def test_claims_and_transitions_to_transcribing(self):
        repo, _ = _repo([_job()])
        job = await repo.claim_next()

        assert job[Keys.STATUS] == str(PodcastJobStatus.TRANSCRIBING)
        assert job[Keys.ATTEMPTS] == 1

    async def test_returns_none_when_queue_empty(self):
        repo, _ = _repo([])
        assert await repo.claim_next() is None

    async def test_does_not_claim_in_flight_or_finished_jobs(self):
        repo, _ = _repo(
            [
                _job(source_id="a.mp3", status=PodcastJobStatus.TRANSCRIBING),
                _job(source_id="b.mp3", status=PodcastJobStatus.COMPLETED),
                _job(source_id="c.mp3", status=PodcastJobStatus.FAILED),
            ]
        )
        assert await repo.claim_next() is None

    async def test_claims_oldest_first(self):
        repo, _ = _repo(
            [
                _job(source_id="new.mp3", created=datetime(2026, 3, 20, tzinfo=UTC)),
                _job(source_id="old.mp3", created=datetime(2026, 3, 1, tzinfo=UTC)),
            ]
        )
        job = await repo.claim_next()

        assert job[Keys.SOURCE_ID] == "old.mp3"

    async def test_a_claimed_job_cannot_be_claimed_again(self):
        """The property that makes multiple workers safe."""
        repo, _ = _repo([_job()])
        first = await repo.claim_next()
        second = await repo.claim_next()

        assert first is not None
        assert second is None


# ============================================================================
# COMPLETION AND FAILURE
# ============================================================================


class TestCompletion:
    async def test_complete_records_chunk_count(self):
        repo, collection = _repo([_job(status=PodcastJobStatus.TRANSCRIBING)])
        await repo.complete("job-ep1.mp3", chunks_stored=42)

        assert collection.docs[0][Keys.STATUS] == str(PodcastJobStatus.COMPLETED)
        assert collection.docs[0][Keys.CHUNKS_STORED] == 42

    async def test_requeue_returns_job_to_the_queue(self):
        repo, collection = _repo([_job(status=PodcastJobStatus.TRANSCRIBING)])
        await repo.fail("job-ep1.mp3", "network blip", requeue=True)

        assert collection.docs[0][Keys.STATUS] == str(PodcastJobStatus.QUEUED)
        assert collection.docs[0][Keys.ERROR] == "network blip"

    async def test_terminal_failure_leaves_the_queue(self):
        """A permanently broken file must stop consuming worker time."""
        repo, collection = _repo([_job(status=PodcastJobStatus.TRANSCRIBING)])
        await repo.fail("job-ep1.mp3", "corrupt audio", requeue=False)

        assert collection.docs[0][Keys.STATUS] == str(PodcastJobStatus.FAILED)

    async def test_failure_reason_is_persisted_not_only_logged(self):
        """So the API can explain why an episode never became queryable."""
        repo, collection = _repo([_job(status=PodcastJobStatus.TRANSCRIBING)])
        await repo.fail("job-ep1.mp3", "ffmpeg missing", requeue=False)

        assert collection.docs[0][Keys.ERROR] == "ffmpeg missing"


# ============================================================================
# STALE RECLAIM — a killed worker must not strand its episode
# ============================================================================


class TestReclaimStale:
    async def test_reclaims_jobs_claimed_before_the_cutoff(self):
        old = datetime(2026, 3, 15, tzinfo=UTC)
        repo, collection = _repo([_job(status=PodcastJobStatus.TRANSCRIBING, started=old)])

        count = await repo.reclaim_stale(old + timedelta(hours=1))

        assert count == 1
        assert collection.docs[0][Keys.STATUS] == str(PodcastJobStatus.QUEUED)

    async def test_leaves_recently_claimed_jobs_alone(self):
        now = datetime(2026, 3, 15, 12, tzinfo=UTC)
        repo, collection = _repo([_job(status=PodcastJobStatus.TRANSCRIBING, started=now)])

        count = await repo.reclaim_stale(now - timedelta(hours=1))

        assert count == 0
        assert collection.docs[0][Keys.STATUS] == str(PodcastJobStatus.TRANSCRIBING)

    async def test_does_not_touch_finished_jobs(self):
        old = datetime(2026, 3, 15, tzinfo=UTC)
        repo, collection = _repo([_job(status=PodcastJobStatus.COMPLETED, started=old)])

        assert await repo.reclaim_stale(old + timedelta(hours=1)) == 0
        assert collection.docs[0][Keys.STATUS] == str(PodcastJobStatus.COMPLETED)


# ============================================================================
# PROGRESS REPORTING
# ============================================================================


class TestStatusCounts:
    async def test_counts_by_status_for_one_show(self):
        repo, _ = _repo(
            [
                _job(source_id="a.mp3", status=PodcastJobStatus.COMPLETED),
                _job(source_id="b.mp3", status=PodcastJobStatus.COMPLETED),
                _job(source_id="c.mp3", status=PodcastJobStatus.QUEUED),
                _job(slug="other", source_id="d.mp3", status=PodcastJobStatus.QUEUED),
            ]
        )
        counts = await repo.status_counts("show")

        assert counts[str(PodcastJobStatus.COMPLETED)] == 2
        assert counts[str(PodcastJobStatus.QUEUED)] == 1

    async def test_unknown_show_has_no_counts(self):
        repo, _ = _repo([_job()])
        assert await repo.status_counts("nope") == {}


# ============================================================================
# WORKER RETRY POLICY
# ============================================================================


class TestWorkerRetryPolicy:
    """The worker decides requeue-vs-fail; the repository only applies it."""

    async def test_requeues_below_the_attempt_limit(self, monkeypatch):
        from background_jobs import podcast_worker

        recorded = {}

        class _Jobs:
            def __init__(self, _db):
                pass

            async def complete(self, *a, **k):
                raise AssertionError("should not complete")

            async def fail(self, job_id, error, requeue):
                recorded["requeue"] = requeue

            async def status_counts(self, slug):
                return {}

        class _Pipeline:
            async def ingest(self, *a, **k):
                raise RuntimeError("transient")

        monkeypatch.setattr(podcast_worker, "PodcastJobsRepository", _Jobs)
        monkeypatch.setattr("rag.ingestion.pipeline.IngestionPipeline", _Pipeline)
        monkeypatch.setattr(podcast_worker, "get_database", lambda: _async_none())

        await podcast_worker._process_job(_job(attempts=1))
        assert recorded["requeue"] is True

    async def test_fails_terminally_at_the_attempt_limit(self, monkeypatch):
        from background_jobs import podcast_worker

        recorded = {}

        class _Jobs:
            def __init__(self, _db):
                pass

            async def fail(self, job_id, error, requeue):
                recorded["requeue"] = requeue

            async def status_counts(self, slug):
                return {}

        class _Pipeline:
            async def ingest(self, *a, **k):
                raise RuntimeError("corrupt audio")

        monkeypatch.setattr(podcast_worker, "PodcastJobsRepository", _Jobs)
        monkeypatch.setattr("rag.ingestion.pipeline.IngestionPipeline", _Pipeline)
        monkeypatch.setattr(podcast_worker, "get_database", lambda: _async_none())

        # Default limit is 3; a job on its 3rd attempt must not go round again.
        await podcast_worker._process_job(_job(attempts=3))
        assert recorded["requeue"] is False


async def _async_none():
    return None


# ============================================================================
# SHOW FINALIZATION
# ============================================================================


class TestFinalizeShow:
    async def test_show_becomes_active_when_queue_drains(self, monkeypatch):
        from background_jobs import podcast_worker

        recorded = {}

        class _Jobs:
            def __init__(self, _db):
                pass

            async def status_counts(self, slug):
                return {str(PodcastJobStatus.COMPLETED): 3}

        class _Catalog:
            def __init__(self, _db):
                pass

            async def set_status(self, slug, status):
                recorded["status"] = status

        monkeypatch.setattr(podcast_worker, "PodcastJobsRepository", _Jobs)
        monkeypatch.setattr(podcast_worker, "PodcastsRepository", _Catalog)

        await podcast_worker._finalize_show_if_drained(None, "show")
        assert recorded["status"] is PodcastStatus.ACTIVE

    async def test_show_stays_ingesting_while_work_remains(self, monkeypatch):
        from background_jobs import podcast_worker

        recorded = {}

        class _Jobs:
            def __init__(self, _db):
                pass

            async def status_counts(self, slug):
                return {str(PodcastJobStatus.COMPLETED): 1, str(PodcastJobStatus.QUEUED): 2}

        class _Catalog:
            def __init__(self, _db):
                pass

            async def set_status(self, slug, status):
                recorded["status"] = status

        monkeypatch.setattr(podcast_worker, "PodcastJobsRepository", _Jobs)
        monkeypatch.setattr(podcast_worker, "PodcastsRepository", _Catalog)

        await podcast_worker._finalize_show_if_drained(None, "show")
        assert "status" not in recorded

    async def test_all_failed_show_is_not_advertised_active(self, monkeypatch):
        """An empty corpus must not be presented as a working one."""
        from background_jobs import podcast_worker

        recorded = {}

        class _Jobs:
            def __init__(self, _db):
                pass

            async def status_counts(self, slug):
                return {str(PodcastJobStatus.FAILED): 4}

        class _Catalog:
            def __init__(self, _db):
                pass

            async def set_status(self, slug, status):
                recorded["status"] = status

        monkeypatch.setattr(podcast_worker, "PodcastJobsRepository", _Jobs)
        monkeypatch.setattr(podcast_worker, "PodcastsRepository", _Catalog)

        await podcast_worker._finalize_show_if_drained(None, "show")
        assert "status" not in recorded
