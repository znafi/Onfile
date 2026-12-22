import asyncio
import json
import logging
import sqlite3
from datetime import datetime
from typing import Any
from uuid import uuid4

from .adapters.base import JobSourceAdapter
from .adapters.company_boards import CompanyBoardsAdapter
from .adapters.greenhouse import GreenhouseAdapter
from .adapters.internship_feed import DEFAULT_TERM, InternshipFeedAdapter
from .adapters.job_apis import AdzunaAdapter, JSearchAdapter, adzuna_keys, jsearch_key
from .adapters.jobright import JobrightAdapter
from .deduplicator import deduplicate_jobs
from .normalizer import normalize_jobs
from .query_generator import generate_queries
from .ranker import apply_ranking

logger = logging.getLogger(__name__)

_SOURCE_ORDER = [
    "internships",
    "jobright",
    "careers",
    "google_jobs",
    "adzuna",
    "greenhouse",
]
# "greenhouse" (nine fixed boards) is kept for older callers; "careers"
# covers those boards and many more.
_DEFAULT_SOURCES = ["internships", "jobright", "careers", "google_jobs", "adzuna"]


def describe_sources() -> list[dict[str, Any]]:
    """What each source is and whether it can run right now."""
    app_id, app_key = adzuna_keys()
    return [
        {"id": "internships", "label": "Simplify internship list", "enabled": True, "needs": None},
        {"id": "jobright", "label": "Jobright job lists", "enabled": True, "needs": None},
        {"id": "careers", "label": "Company career pages", "enabled": True, "needs": None},
        {
            "id": "google_jobs",
            "label": "Google for Jobs (LinkedIn, Indeed, Glassdoor)",
            "enabled": bool(jsearch_key()),
            "needs": "JSEARCH_API_KEY",
        },
        {
            "id": "adzuna",
            "label": "Adzuna",
            "enabled": bool(app_id and app_key),
            "needs": "ADZUNA_APP_ID and ADZUNA_APP_KEY",
        },
    ]
# Most results a single search keeps. The internship feed is filtered
# locally and comes back newest first, so it gets a bigger share.
_MAX_NEW_JOBS = 300
_FEED_MAX_RESULTS = 200


def _parse_json_array(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str):
        try:
            payload = json.loads(raw)
            return payload if isinstance(payload, list) else []
        except json.JSONDecodeError:
            return []
    return []


def _load_profile(db_conn: sqlite3.Connection, user_profile: dict[str, Any] | None) -> dict[str, Any] | None:
    """Best-effort profile lookup, used only to enrich ranking (skills,
    experience). A search no longer requires a profile to exist — see
    run_discovery's `query` argument, which lets the caller specify what to
    search for directly instead of relying on resume-derived role matches.
    """
    if user_profile is not None:
        return user_profile
    # Most recently touched profile, regardless of id — resume uploads via
    # /profile/resume create a fresh profile id each time rather than a
    # fixed 'local' row, so picking the newest one is what actually reflects
    # "whatever resume was uploaded last".
    row = db_conn.execute(
        "SELECT * FROM user_profile ORDER BY updated_at DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    return dict(row)


def _build_queries_from_profile(profile: dict[str, Any]) -> list[str]:
    role_interests = _parse_json_array(profile.get("role_interests_json"))
    profile_location = str(profile.get("location") or "remote").strip() or "remote"
    ordered_queries: list[str] = []
    seen: set[str] = set()

    for interest in role_interests:
        if not isinstance(interest, dict):
            continue
        role = str(interest.get("title") or "").strip()
        if not role:
            continue
        remote = bool(interest.get("remote", False))
        raw_locations = interest.get("locations")
        if isinstance(raw_locations, list) and raw_locations:
            locations = [str(item).strip() for item in raw_locations if str(item).strip()]
        else:
            locations = [profile_location]
        if not locations:
            locations = ["remote"]

        for location in locations:
            for query in generate_queries(role, location, remote):
                normalized = query.strip().lower()
                if normalized in seen:
                    continue
                seen.add(normalized)
                ordered_queries.append(query)
    return ordered_queries


def _insert_jobs(db_conn: sqlite3.Connection, jobs: list[dict[str, Any]]) -> None:
    if not jobs:
        return
    db_conn.executemany(
        """
        INSERT OR IGNORE INTO jobs (
            id, title, company, location, remote, description, skills_required_json,
            source, source_url, match_score, match_tier, skill_match, experience_match,
            role_match, posted_date, discovered_at, is_archived
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                job["id"],
                job["title"],
                job["company"],
                job["location"],
                job["remote"],
                job["description"],
                job["skills_required_json"],
                job["source"],
                job["source_url"],
                job["match_score"],
                job["match_tier"],
                job.get("skill_match", job["match_score"]),
                job.get("experience_match", 0.75),
                job.get("role_match", 0.5),
                job["posted_date"],
                job["discovered_at"],
                job["is_archived"],
            )
            for job in jobs
        ],
    )
    db_conn.commit()


def _resolve_sources(
    requested_sources: list[str] | None,
) -> list[str]:
    candidate = requested_sources or _DEFAULT_SOURCES
    seen: set[str] = set()
    resolved: list[str] = []
    for source in candidate:
        normalized = str(source).strip().lower()
        if normalized not in _SOURCE_ORDER:
            continue
        if normalized in seen:
            continue
        seen.add(normalized)
        resolved.append(normalized)
    return resolved or _DEFAULT_SOURCES


def _build_adapters(
    sources: list[str],
    *,
    location: str | None = None,
    remote: bool = False,
    term: str = DEFAULT_TERM,
    internships_only: bool = True,
) -> dict[str, JobSourceAdapter]:
    adapters: dict[str, JobSourceAdapter] = {}
    common = {"location": location, "remote": remote}
    for source in sources:
        if source == "greenhouse":
            adapters[source] = GreenhouseAdapter()
        elif source == "internships":
            adapters[source] = InternshipFeedAdapter(term=term, **common)
        elif source == "jobright":
            adapters[source] = JobrightAdapter(**common)
        elif source == "careers":
            adapters[source] = CompanyBoardsAdapter(internships_only=internships_only, **common)
        elif source == "google_jobs":
            adapters[source] = JSearchAdapter(internships_only=internships_only, **common)
        elif source == "adzuna":
            adapters[source] = AdzunaAdapter(internships_only=internships_only, **common)
    return adapters


async def _collect_raw_jobs(
    adapters: dict[str, JobSourceAdapter],
    queries: list[str],
    max_results_per_query: int,
) -> list[Any]:
    async def run_one(name: str, adapter: JobSourceAdapter) -> list[Any]:
        # One source failing must not lose the others' results.
        try:
            if getattr(adapter, "single_query", False):
                # queries[0] is the plain role; location is handled by the adapter.
                return await adapter.search(queries[0], max_results=_FEED_MAX_RESULTS)
            found: list[Any] = []
            for query in queries:
                found.extend(await adapter.search(query, max_results=max_results_per_query))
            return found
        except Exception:
            logger.warning("Job source failed: %s", name, exc_info=True)
            return []

    # Sources run side by side; results keep the order sources were asked in.
    batches = await asyncio.gather(*(run_one(name, adapter) for name, adapter in adapters.items()))
    collected: list[Any] = []
    for name, batch in zip(adapters, batches):
        logger.info("Job source %s returned %d", name, len(batch))
        collected.extend(batch)
    return collected


async def run_discovery(
    db_conn: sqlite3.Connection,
    user_profile: dict[str, Any] | None = None,
    sources: list[str] | None = None,
    *,
    max_results_per_query: int = 20,
    query: str | None = None,
    location: str | None = None,
    remote: bool = False,
    term: str = DEFAULT_TERM,
    internships_only: bool = True,
) -> dict[str, Any]:
    """Run a job search against public sources.

    `query` lets the caller specify exactly what to search for (e.g.
    "backend engineer intern"), the same way you'd type a search into the
    original careersavers UI — this is the primary path. When `query` is
    omitted, discovery falls back to generating queries from the active
    profile's resume-derived role interests, same as before.

    A profile is no longer required to run a search at all; when present
    (most recently uploaded resume) it's used only to enrich ranking with
    skill/experience match scores.
    """
    resolved_sources = _resolve_sources(sources)
    source_label = ",".join(resolved_sources)
    run_id = f"discovery-{uuid4().hex[:10]}"
    started_at = datetime.utcnow().isoformat()
    db_conn.execute(
        """
        INSERT INTO discovery_runs (id, started_at, source, status)
        VALUES (?, ?, ?, ?)
        """,
        (run_id, started_at, source_label, "running"),
    )
    db_conn.commit()

    try:
        profile = _load_profile(db_conn, user_profile) or {}

        cleaned_query = (query or "").strip()
        if cleaned_query:
            queries = generate_queries(cleaned_query, (location or "remote").strip() or "remote", remote)
            # Give ranking something to compare job titles against even
            # when there's no resume-derived profile yet.
            if not _parse_json_array(profile.get("role_interests_json")):
                profile = {**profile, "role_interests_json": json.dumps([{"title": cleaned_query}])}
        else:
            queries = _build_queries_from_profile(profile)

        if not queries:
            logger.info("Discovery skipped: no search query and no role interests available")
            completed_at = datetime.utcnow().isoformat()
            db_conn.execute(
                """
                UPDATE discovery_runs
                SET completed_at = ?, jobs_found = 0, jobs_new = 0, status = ?
                WHERE id = ?
                """,
                (completed_at, "skipped_no_query", run_id),
            )
            db_conn.commit()
            return {"run_id": run_id, "jobs_found": 0, "jobs_new": 0, "status": "skipped_no_query"}

        adapters = _build_adapters(
            resolved_sources, location=location, remote=remote, term=term, internships_only=internships_only
        )
        raw_jobs = await _collect_raw_jobs(
            adapters,
            queries,
            max_results_per_query=max(max_results_per_query, 1),
        )

        normalized = normalize_jobs(raw_jobs)
        existing_rows = db_conn.execute("SELECT id, title, company FROM jobs").fetchall()
        existing_ids = {str(row["id"]) for row in existing_rows}
        existing_pairs = [
            (str(row["title"] or ""), str(row["company"] or ""))
            for row in existing_rows
        ]

        deduped = deduplicate_jobs(normalized, existing_ids, existing_pairs)
        ranked = [apply_ranking(job, profile) for job in deduped][:_MAX_NEW_JOBS]
        _insert_jobs(db_conn, ranked)

        completed_at = datetime.utcnow().isoformat()
        db_conn.execute(
            """
            UPDATE discovery_runs
            SET completed_at = ?, jobs_found = ?, jobs_new = ?, status = ?
            WHERE id = ?
            """,
            (completed_at, len(normalized), len(ranked), "completed", run_id),
        )
        db_conn.commit()
        return {
            "run_id": run_id,
            "jobs_found": len(normalized),
            "jobs_new": len(ranked),
            "status": "completed",
            "sources": resolved_sources,
        }
    except Exception:
        logger.exception("Discovery run failed")
        completed_at = datetime.utcnow().isoformat()
        db_conn.execute(
            """
            UPDATE discovery_runs
            SET completed_at = ?, status = ?
            WHERE id = ?
            """,
            (completed_at, "failed", run_id),
        )
        db_conn.commit()
        raise
