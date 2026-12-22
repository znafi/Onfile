"""Job search APIs that need a (free) key.

- JSearch returns Google for Jobs results. Google indexes postings from
  LinkedIn, Indeed, Glassdoor, ZipRecruiter and company sites, so this is
  how those boards' postings reach the app without scraping them.
  Key: JSEARCH_API_KEY (openwebninja.com).
- Adzuna is a job-board aggregator with a Canadian index.
  Keys: ADZUNA_APP_ID and ADZUNA_APP_KEY (developer.adzuna.com).

Each adapter returns nothing when its key is not set.
"""

import asyncio
import json
import logging
import os
import re
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .base import JobSourceAdapter, RawJobData
from .internship_feed import country_code, is_internship_title, matches_query, query_terms

logger = logging.getLogger(__name__)

JSEARCH_URL = "https://api.openwebninja.com/jsearch/search"
ADZUNA_URL = "https://api.adzuna.com/v1/api/jobs/{country}/search/{page}"


def jsearch_key() -> str:
    return os.environ.get("JSEARCH_API_KEY", "").strip()


def adzuna_keys() -> tuple[str, str]:
    return os.environ.get("ADZUNA_APP_ID", "").strip(), os.environ.get("ADZUNA_APP_KEY", "").strip()


def _get_json(url: str, headers: dict[str, str] | None = None) -> Any:
    request = Request(url, headers={"User-Agent": "OnFile/0.1", "Accept": "application/json", **(headers or {})})
    with urlopen(request, timeout=30) as response:  # noqa: S310
        return json.loads(response.read().decode("utf-8"))


def _search_text(query: str, internships_only: bool) -> str:
    text = query.strip()
    if internships_only and not is_internship_title(text):
        text = f"{text} intern"
    return text


def _where(location: str | None) -> str:
    wanted = (location or "").strip()
    return "" if wanted.lower() in {"", "remote", "anywhere"} else wanted


def parse_jsearch(payload: Any, terms: list[str], internships_only: bool) -> list[RawJobData]:
    results: list[RawJobData] = []
    for item in (payload or {}).get("data") or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get("job_title") or "").strip()
        link = str(item.get("job_apply_link") or "").strip()
        if not (title and link):
            continue
        if internships_only and not (
            is_internship_title(title) or str(item.get("job_employment_type") or "").lower().startswith("intern")
        ):
            continue
        if not matches_query(terms, title, ""):
            continue
        publisher = str(item.get("job_publisher") or "").strip()
        location = str(item.get("job_location") or "").strip()
        if not location:
            location = ", ".join(
                str(part) for part in [item.get("job_city"), item.get("job_state"), item.get("job_country")] if part
            )
        if item.get("job_is_remote") and "remote" not in location.lower():
            location = f"{location}; Remote".strip("; ")
        note = f"Found on Google for Jobs{f' via {publisher}' if publisher else ''}"
        results.append(
            RawJobData(
                title=title,
                company=str(item.get("employer_name") or "").strip() or "Unknown company",
                location=location or "Unspecified",
                description=f"{str(item.get('job_description') or '').strip()[:8000]}\n\n{note}".strip(),
                source_url=link,
                source="google_jobs",
                posted_date=str(item.get("job_posted_at_datetime_utc") or "")[:10] or None,
            )
        )
    return results


def parse_adzuna(payload: Any, terms: list[str], internships_only: bool) -> list[RawJobData]:
    results: list[RawJobData] = []
    for item in (payload or {}).get("results") or []:
        if not isinstance(item, dict):
            continue
        title = re.sub(r"</?strong>", "", str(item.get("title") or "")).strip()
        link = str(item.get("redirect_url") or "").strip()
        if not (title and link):
            continue
        if internships_only and not is_internship_title(title):
            continue
        if not matches_query(terms, title, ""):
            continue
        company = item.get("company") if isinstance(item.get("company"), dict) else {}
        place = item.get("location") if isinstance(item.get("location"), dict) else {}
        results.append(
            RawJobData(
                title=title,
                company=str(company.get("display_name") or "").strip() or "Unknown company",
                location=str(place.get("display_name") or "").strip() or "Unspecified",
                description=f"{re.sub(r'</?strong>', '', str(item.get('description') or '')).strip()}\n\nFound on Adzuna".strip(),
                source_url=link,
                source="adzuna",
                posted_date=str(item.get("created") or "")[:10] or None,
            )
        )
    return results


class JSearchAdapter(JobSourceAdapter):
    """Google for Jobs results (LinkedIn, Indeed, Glassdoor and more)."""

    single_query = True

    def __init__(self, *, location: str | None = None, remote: bool = False, internships_only: bool = True, pages: int = 3) -> None:
        self.location = location
        self.remote = remote
        self.internships_only = internships_only
        self.pages = pages

    async def search(self, query: str, max_results: int = 20) -> list[RawJobData]:
        key = jsearch_key()
        if not key:
            return []
        where = _where(self.location)
        text = _search_text(query, self.internships_only)
        params = {
            "query": f"{text} jobs in {where}" if where else f"{text} jobs",
            "page": 1,
            "num_pages": self.pages,
            "country": country_code(self.location),
            "date_posted": "month",
        }
        if self.internships_only:
            params["employment_types"] = "INTERN"
        if self.remote and not where:
            params["work_from_home"] = "true"
        try:
            payload = await asyncio.to_thread(_get_json, f"{JSEARCH_URL}?{urlencode(params)}", {"x-api-key": key})
        except Exception:
            logger.warning("JSearch request failed", exc_info=True)
            return []
        return parse_jsearch(payload, query_terms(query), self.internships_only)[:max_results]


class AdzunaAdapter(JobSourceAdapter):
    single_query = True

    def __init__(self, *, location: str | None = None, remote: bool = False, internships_only: bool = True, pages: int = 2) -> None:
        self.location = location
        self.remote = remote
        self.internships_only = internships_only
        self.pages = pages

    async def search(self, query: str, max_results: int = 20) -> list[RawJobData]:
        app_id, app_key = adzuna_keys()
        if not (app_id and app_key):
            return []
        country = country_code(self.location)
        where = _where(self.location)
        if where.lower() in {"canada", "ca", "canadian"}:
            where = ""
        terms = query_terms(query)
        results: list[RawJobData] = []
        for page in range(1, self.pages + 1):
            params = {
                "app_id": app_id,
                "app_key": app_key,
                "what": _search_text(query, self.internships_only),
                "results_per_page": 50,
                "max_days_old": 45,
                "sort_by": "date",
                "content-type": "application/json",
            }
            if where:
                params["where"] = where
            url = f"{ADZUNA_URL.format(country=country, page=page)}?{urlencode(params)}"
            try:
                payload = await asyncio.to_thread(_get_json, url)
            except Exception:
                logger.warning("Adzuna request failed", exc_info=True)
                break
            found = parse_adzuna(payload, terms, self.internships_only)
            results.extend(found)
            if len((payload or {}).get("results") or []) < 50:
                break
        return results[:max_results]
