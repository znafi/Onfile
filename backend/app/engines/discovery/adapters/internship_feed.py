"""Internship feed adapter — pulls the community-maintained Simplify
internship list (github.com/SimplifyJobs/Summer2027-Internships), which is
updated daily and covers thousands of US and Canadian internships, including
large-company ATS postings (Workday, etc.) that per-company board APIs miss.

The list has no job descriptions, only title, company, locations, term,
category and an apply link, so matching runs on the title and category, and
location is filtered here rather than through the query text.
"""

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any
from urllib.request import Request, urlopen

from .base import JobSourceAdapter, RawJobData

logger = logging.getLogger(__name__)

FEED_URL = "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/dev/.github/scripts/listings.json"
DEFAULT_TERM = "Summer 2027"
_CACHE_TTL_SECONDS = 30 * 60
_feed_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}

# Words that describe the kind of posting rather than the role itself; the
# feed is internships only, so they never narrow anything down.
_STOP_WORDS = {
    "intern", "interns", "internship", "internships", "coop", "co", "op",
    "student", "summer", "fall", "winter", "spring", "2026", "2027", "2028",
    "entry", "level", "junior", "jr", "new", "grad", "remote", "hybrid",
    "the", "a", "an", "and", "or", "of", "in", "for", "at", "to", "role", "roles", "job", "jobs",
}

# A query word matches a title if the title has any word from the same group.
_SYNONYM_GROUPS = [
    {"engineer", "engineering", "developer", "development", "dev", "sde", "swe", "programmer"},
    {"software", "swe", "sde", "fullstack", "backend", "frontend", "web", "mobile", "application", "platform"},
    {"ai", "ml", "machine", "learning", "artificial", "intelligence", "llm", "genai"},
    {"data", "analytics", "analyst", "scientist", "science"},
    {"frontend", "front", "ui", "web", "react"},
    {"backend", "back", "server", "api", "infrastructure"},
    {"devops", "sre", "reliability", "infrastructure", "cloud", "platform"},
    {"security", "cybersecurity", "cyber", "infosec"},
    {"product", "pm"},
]

_PROVINCES = {
    "alberta": "AB", "ab": "AB",
    "british columbia": "BC", "bc": "BC",
    "ontario": "ON", "on": "ON",
    "quebec": "QC", "québec": "QC", "qc": "QC",
    "manitoba": "MB", "mb": "MB",
    "saskatchewan": "SK", "sk": "SK",
    "nova scotia": "NS", "ns": "NS",
    "new brunswick": "NB", "nb": "NB",
    "newfoundland": "NL", "nl": "NL",
    "prince edward island": "PE", "pei": "PE", "pe": "PE",
}
_CANADA_WORDS = {"canada", "ca", "canadian"}


def _fetch_listings(url: str) -> list[dict[str, Any]]:
    request = Request(url, headers={"User-Agent": "OnFile/0.1", "Accept": "application/json"})
    with urlopen(request, timeout=45) as response:  # noqa: S310
        payload = json.loads(response.read().decode("utf-8"))
    return payload if isinstance(payload, list) else []


def _words(text: str) -> list[str]:
    # "Front-End" -> "frontend", "Co-op" -> "coop", "AI/ML" -> "ai", "ml"
    joined = re.sub(r"(?<=[a-z])-(?=[a-z])", "", text.lower())
    return [piece for piece in re.split(r"[^a-z0-9]+", joined) if piece]


def query_terms(query: str) -> list[str]:
    return [word for word in _words(query) if word not in _STOP_WORDS]


def _expand(word: str) -> set[str]:
    expanded = {word}
    for group in _SYNONYM_GROUPS:
        if word in group:
            expanded |= group
    return expanded


def matches_query(terms: list[str], title: str, category: str) -> bool:
    """Every query word (or a synonym of it) must appear in the title or category."""
    if not terms:
        return True
    haystack = set(_words(f"{title} {category}"))
    return all(_expand(term) & haystack for term in terms)


def matches_location(locations: list[str], location: str | None, remote: bool) -> bool:
    joined = " | ".join(locations)
    lowered = joined.lower()
    has_remote = "remote" in lowered
    wanted = (location or "").strip().lower()
    if wanted in {"", "anywhere"}:
        return True
    if wanted == "remote":
        return has_remote

    if wanted in _CANADA_WORDS:
        hit = "canada" in lowered
    elif wanted in _PROVINCES:
        code = _PROVINCES[wanted]
        names = [name for name, value in _PROVINCES.items() if value == code and len(name) > 3]
        hit = any(re.search(rf",\s*{code}\b", place) for place in locations) or any(
            name in lowered for name in names
        )
    else:
        # "Edmonton, AB" / "Edmonton AB" -> match on the city part.
        city = re.split(r",|\s+(?:ab|bc|on|qc|mb|sk|ns|nb|nl|pe)$", wanted)[0].strip()
        hit = bool(city) and city in lowered
    return hit or (remote and has_remote)


_INTERN_TITLE = re.compile(r"\b(intern|interns|internship|internships|co-?op|student|apprentice|summer\s+20\d\d)\b", re.I)

_CANADIAN_CITIES = {
    "toronto", "vancouver", "montreal", "montréal", "calgary", "edmonton", "ottawa", "waterloo",
    "kitchener", "winnipeg", "halifax", "victoria", "mississauga", "markham", "burnaby",
    "saskatoon", "regina", "quebec city", "london on", "hamilton", "kelowna", "fredericton",
}


def is_internship_title(title: str) -> bool:
    """True for internship, co-op and student roles."""
    return bool(_INTERN_TITLE.search(title or ""))


def country_code(location: str | None) -> str:
    """'ca' when the location is in Canada, otherwise 'us'."""
    wanted = (location or "").strip().lower()
    if not wanted:
        return "us"
    parts = [part for part in re.split(r"[,\s]+", wanted) if part]
    if wanted in _CANADA_WORDS or wanted in _PROVINCES or "canada" in wanted:
        return "ca"
    if any(part in _PROVINCES and len(part) == 2 for part in parts[1:]):
        return "ca"
    if any(city in wanted for city in _CANADIAN_CITIES):
        return "ca"
    return "us"


def _iso_date(epoch: Any) -> str | None:
    try:
        return datetime.fromtimestamp(int(epoch), tz=timezone.utc).date().isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _describe(item: dict[str, Any], term: str) -> str:
    parts = [term]
    if item.get("category"):
        parts.append(str(item["category"]))
    posted = _iso_date(item.get("date_posted"))
    if posted:
        parts.append(f"posted {posted}")
    sponsorship = str(item.get("sponsorship") or "").strip()
    if sponsorship and sponsorship != "Other":
        parts.append(sponsorship)
    locations = ", ".join(item.get("locations") or [])
    lines = [" · ".join(parts)]
    if locations:
        lines.append(f"Locations: {locations}")
    lines.append("Source: Simplify internship list")
    return "\n".join(lines)


def filter_listings(
    listings: list[dict[str, Any]],
    query: str,
    *,
    term: str = DEFAULT_TERM,
    location: str | None = None,
    remote: bool = False,
) -> list[dict[str, Any]]:
    """Open, visible listings for `term` that match the query and location, newest first."""
    terms = query_terms(query)
    kept = []
    for item in listings:
        if not isinstance(item, dict):
            continue
        if not item.get("active") or not item.get("is_visible", True):
            continue
        if term and term not in (item.get("terms") or []):
            continue
        if not item.get("url") or not item.get("title"):
            continue
        if not matches_query(terms, str(item.get("title")), str(item.get("category") or "")):
            continue
        if not matches_location(list(item.get("locations") or []), location, remote):
            continue
        kept.append(item)
    kept.sort(key=lambda item: int(item.get("date_posted") or 0), reverse=True)
    return kept


class InternshipFeedAdapter(JobSourceAdapter):
    # The feed is filtered locally, so one search with the plain role is
    # enough; the orchestrator skips the location/modifier query variants.
    single_query = True

    def __init__(
        self,
        *,
        term: str = DEFAULT_TERM,
        location: str | None = None,
        remote: bool = False,
        url: str = FEED_URL,
    ) -> None:
        self.term = term
        self.location = location
        self.remote = remote
        self.url = url

    async def _listings(self) -> list[dict[str, Any]]:
        cached = _feed_cache.get(self.url)
        if cached and time.time() - cached[0] < _CACHE_TTL_SECONDS:
            return cached[1]
        try:
            listings = await asyncio.to_thread(_fetch_listings, self.url)
        except Exception:
            logger.warning("Internship feed fetch failed: %s", self.url, exc_info=True)
            return cached[1] if cached else []
        _feed_cache[self.url] = (time.time(), listings)
        return listings

    async def search(self, query: str, max_results: int = 20) -> list[RawJobData]:
        listings = await self._listings()
        kept = filter_listings(listings, query, term=self.term, location=self.location, remote=self.remote)
        results = []
        for item in kept[:max_results]:
            results.append(
                RawJobData(
                    title=str(item["title"]).strip(),
                    company=str(item.get("company_name") or "").strip(),
                    location="; ".join(item.get("locations") or []) or "Unspecified",
                    description=_describe(item, self.term),
                    source_url=str(item["url"]).strip(),
                    source="internships",
                    posted_date=_iso_date(item.get("date_posted")),
                )
            )
        return results
