import re
from difflib import SequenceMatcher
from typing import Any


def _similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


def _norm(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().lower()


def deduplicate_jobs(
    jobs: list[dict[str, Any]],
    existing_job_ids: set[str],
    existing_title_company: list[tuple[str, str]] | None = None,
    threshold: float = 0.85,
) -> list[dict[str, Any]]:
    """Drop jobs already stored or repeated in this batch.

    A job counts as a repeat when its id matches, or when the same company
    already has a near-identical title. Titles are only compared within one
    company: two companies hiring a "Software Engineer Intern" are two jobs.
    """
    seen_titles: dict[str, list[str]] = {}
    for title, company in existing_title_company or []:
        if _norm(title):
            seen_titles.setdefault(_norm(company), []).append(_norm(title))

    accepted: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for job in jobs:
        job_id = str(job.get("id") or "")
        if not job_id:
            continue
        if job_id in existing_job_ids or job_id in seen_ids:
            continue

        title = _norm(job.get("title"))
        company = _norm(job.get("company"))
        if title:
            same_company = seen_titles.get(company, [])
            if any(_similarity(title, candidate) > threshold for candidate in same_company):
                continue

        seen_ids.add(job_id)
        accepted.append(job)
        if title:
            seen_titles.setdefault(company, []).append(title)
    return accepted
