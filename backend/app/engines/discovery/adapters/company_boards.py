"""Company career pages — reads jobs straight from the hiring systems
companies run their careers pages on (Greenhouse, Lever, Ashby,
SmartRecruiters), through each system's public job-board API.

These APIs list one company at a time, so the adapter needs to know which
companies to ask. It works that out itself: every apply link in the
internship feed that points at one of these systems names a company board,
and boards whose company hires in the searched location are asked first.
Extra boards can be added in app/data/company_boards.json.
"""

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote
from urllib.request import Request, urlopen

from .base import JobSourceAdapter, RawJobData
from .internship_feed import (
    InternshipFeedAdapter,
    is_internship_title,
    matches_location,
    matches_query,
    query_terms,
)

logger = logging.getLogger(__name__)

_EXTRA_BOARDS_PATH = Path(__file__).resolve().parents[3] / "data" / "company_boards.json"
_CACHE_TTL_SECONDS = 30 * 60
_board_cache: dict[tuple[str, str], tuple[float, list[dict[str, Any]]]] = {}
MAX_BOARDS = 120
_CONCURRENCY = 8

_BOARD_PATTERNS = [
    ("greenhouse", re.compile(r"greenhouse\.io/embed/job_app\?(?:.*&)?for=([A-Za-z0-9_-]+)")),
    ("greenhouse", re.compile(r"(?:job-boards|boards)(?:\.eu)?\.greenhouse\.io/([A-Za-z0-9_-]+)")),
    ("lever", re.compile(r"jobs(?:\.eu)?\.lever\.co/([A-Za-z0-9_.-]+)")),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([^/?#\s]+)")),
    ("smartrecruiters", re.compile(r"jobs\.smartrecruiters\.com/([^/?#\s]+)")),
]


def board_from_url(url: str) -> tuple[str, str] | None:
    """('lever', 'plaid') for https://jobs.lever.co/plaid/abc, else None."""
    for system, pattern in _BOARD_PATTERNS:
        match = pattern.search(url or "")
        if match and match.group(1).lower() not in {"embed", "oneclick-ui"}:
            return system, unquote(match.group(1))
    return None


def boards_from_listings(
    listings: list[dict[str, Any]], location: str | None, remote: bool, limit: int = MAX_BOARDS
) -> list[tuple[str, str, str]]:
    """(system, board, company) for companies in the feed, those hiring in
    the searched location first, most recently active first."""
    best: dict[tuple[str, str], tuple[int, int, str]] = {}
    for item in listings:
        if not isinstance(item, dict):
            continue
        board = board_from_url(str(item.get("url") or ""))
        if not board:
            continue
        local = 1 if matches_location(list(item.get("locations") or []), location, remote) else 0
        rank = (local, int(item.get("date_posted") or 0), str(item.get("company_name") or board[1]))
        if board not in best or rank[:2] > best[board][:2]:
            best[board] = rank
    ordered = sorted(best.items(), key=lambda pair: pair[1][:2], reverse=True)
    return [(system, slug, rank[2]) for (system, slug), rank in ordered[:limit]]


def _extra_boards() -> list[tuple[str, str, str]]:
    try:
        payload = json.loads(_EXTRA_BOARDS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    boards = []
    for system in ("greenhouse", "lever", "ashby", "smartrecruiters"):
        for slug in payload.get(system) or []:
            if isinstance(slug, str) and slug.strip():
                boards.append((system, slug.strip(), slug.strip().replace("-", " ").title()))
    return boards


def _get_json(url: str) -> Any:
    request = Request(url, headers={"User-Agent": "OnFile/0.1", "Accept": "application/json"})
    with urlopen(request, timeout=20) as response:  # noqa: S310
        return json.loads(response.read().decode("utf-8"))


def _ms_to_date(value: Any) -> str | None:
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc).date().isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _strip_html(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text or "")).strip()


def fetch_board(system: str, slug: str) -> list[dict[str, Any]]:
    """Every open job on one company board, in one common shape."""
    safe = quote(slug, safe="")
    jobs: list[dict[str, Any]] = []
    if system == "greenhouse":
        payload = _get_json(f"https://boards-api.greenhouse.io/v1/boards/{safe}/jobs?content=true")
        for item in payload.get("jobs") or []:
            location = item.get("location") if isinstance(item.get("location"), dict) else {}
            jobs.append({
                "title": item.get("title"), "url": item.get("absolute_url"),
                "location": location.get("name") or "", "remote": False,
                "description": _strip_html(_unescape(str(item.get("content") or ""))),
                "posted_date": str(item.get("first_published") or item.get("updated_at") or "")[:10] or None,
            })
    elif system == "lever":
        payload = _get_json(f"https://api.lever.co/v0/postings/{safe}?mode=json")
        for item in payload if isinstance(payload, list) else []:
            categories = item.get("categories") if isinstance(item.get("categories"), dict) else {}
            jobs.append({
                "title": item.get("text"), "url": item.get("hostedUrl"),
                "location": categories.get("location") or "",
                "remote": str(item.get("workplaceType") or "").lower() == "remote",
                "description": str(item.get("descriptionPlain") or ""),
                "posted_date": _ms_to_date(item.get("createdAt")),
            })
    elif system == "ashby":
        payload = _get_json(f"https://api.ashbyhq.com/posting-api/job-board/{safe}")
        for item in payload.get("jobs") or []:
            if item.get("isListed") is False:
                continue
            jobs.append({
                "title": item.get("title"), "url": item.get("jobUrl") or item.get("applyUrl"),
                "location": item.get("location") or "", "remote": bool(item.get("isRemote")),
                "description": str(item.get("descriptionPlain") or ""),
                "posted_date": str(item.get("publishedAt") or "")[:10] or None,
            })
    elif system == "smartrecruiters":
        payload = _get_json(f"https://api.smartrecruiters.com/v1/companies/{safe}/postings?limit=100")
        for item in payload.get("content") or []:
            location = item.get("location") if isinstance(item.get("location"), dict) else {}
            place = ", ".join(
                str(part) for part in [location.get("city"), location.get("region"), str(location.get("country") or "").upper()] if part
            )
            jobs.append({
                "title": item.get("name"),
                "url": f"https://jobs.smartrecruiters.com/{safe}/{item.get('id')}" if item.get("id") else None,
                "location": place.replace(", CA", ", Canada") if str(location.get("country") or "").lower() == "ca" else place,
                "remote": bool(location.get("remote")),
                "description": "",
                "posted_date": str(item.get("releasedDate") or "")[:10] or None,
            })
    return [job for job in jobs if job.get("title") and job.get("url")]


def _unescape(text: str) -> str:
    import html

    return html.unescape(text)


class CompanyBoardsAdapter(JobSourceAdapter):
    single_query = True

    def __init__(
        self,
        *,
        location: str | None = None,
        remote: bool = False,
        internships_only: bool = True,
        max_boards: int = MAX_BOARDS,
    ) -> None:
        self.location = location
        self.remote = remote
        self.internships_only = internships_only
        self.max_boards = max_boards

    async def _boards(self) -> list[tuple[str, str, str]]:
        listings = await InternshipFeedAdapter()._listings()
        boards = boards_from_listings(listings, self.location, self.remote, self.max_boards)
        known = {(system, slug.lower()) for system, slug, _ in boards}
        for system, slug, company in _extra_boards():
            if (system, slug.lower()) not in known:
                boards.append((system, slug, company))
        return boards

    async def _jobs(self, system: str, slug: str, gate: asyncio.Semaphore) -> list[dict[str, Any]]:
        cached = _board_cache.get((system, slug))
        if cached and time.time() - cached[0] < _CACHE_TTL_SECONDS:
            return cached[1]
        async with gate:
            try:
                jobs = await asyncio.to_thread(fetch_board, system, slug)
            except Exception:
                logger.debug("Board fetch failed: %s/%s", system, slug, exc_info=True)
                return cached[1] if cached else []
        _board_cache[(system, slug)] = (time.time(), jobs)
        return jobs

    async def search(self, query: str, max_results: int = 20) -> list[RawJobData]:
        terms = query_terms(query)
        boards = await self._boards()
        gate = asyncio.Semaphore(_CONCURRENCY)
        per_board = await asyncio.gather(*(self._jobs(system, slug, gate) for system, slug, _ in boards))
        results: list[RawJobData] = []
        for (system, _, company), jobs in zip(boards, per_board):
            for job in jobs:
                title = str(job["title"]).strip()
                if self.internships_only and not is_internship_title(title):
                    continue
                if not matches_query(terms, title, ""):
                    continue
                places = [str(job.get("location") or "")]
                if job.get("remote"):
                    places.append("Remote")
                if not matches_location(places, self.location, self.remote):
                    continue
                results.append(
                    RawJobData(
                        title=title,
                        company=company,
                        location=str(job.get("location") or "") or "Unspecified",
                        description=(str(job.get("description") or "")[:8000] or f"Source: {company} careers page"),
                        source_url=str(job["url"]).strip(),
                        source=system,
                        posted_date=job.get("posted_date"),
                    )
                )
        results.sort(key=lambda job: job.posted_date or "", reverse=True)
        return results[:max_results]
