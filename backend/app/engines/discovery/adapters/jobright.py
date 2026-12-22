"""Jobright adapter — reads the public job lists Jobright publishes on GitHub
(github.com/jobright-ai), which are refreshed through the day and cover US
and Canadian internships. Each list holds the most recent postings only, so
results build up as searches are run over time.

Apply links open the posting's page on jobright.ai.
"""

import asyncio
import logging
import re
import time
from datetime import date
from urllib.request import Request, urlopen

from .base import JobSourceAdapter, RawJobData
from .internship_feed import matches_location, matches_query, query_terms

logger = logging.getLogger(__name__)

_RAW = "https://raw.githubusercontent.com/jobright-ai/{repo}/master/README.md"
# (repository, category used for matching the search words)
LISTS = [
    ("2026-Software-Engineer-Internship", "Software Engineering"),
    ("2026-Data-Analysis-Internship", "Data Analysis"),
    ("2026-Engineer-Internship", "Engineering"),
    ("2026-Product-Management-Internship", "Product Management"),
    ("2026-Business-Analyst-Internship", "Business Analyst"),
]
_CACHE_TTL_SECONDS = 30 * 60
_list_cache: dict[str, tuple[float, str]] = {}

_LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_MONTHS = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
)}


def _fetch_text(url: str) -> str:
    request = Request(url, headers={"User-Agent": "OnFile/0.1"})
    with urlopen(request, timeout=30) as response:  # noqa: S310
        return response.read().decode("utf-8", errors="replace")


def _posted_date(text: str, today: date | None = None) -> str | None:
    """'Dec 21' -> ISO date. The lists carry no year, so a date that would
    land in the future belongs to last year."""
    match = re.match(r"\s*([A-Za-z]{3})[a-z]*\s+(\d{1,2})\s*$", text or "")
    if not match or match.group(1).lower() not in _MONTHS:
        return None
    today = today or date.today()
    try:
        parsed = date(today.year, _MONTHS[match.group(1).lower()], int(match.group(2)))
    except ValueError:
        return None
    if (parsed - today).days > 7:
        parsed = parsed.replace(year=today.year - 1)
    return parsed.isoformat()


def _clean_link(url: str) -> str:
    return re.sub(r"[?&]utm_[a-z]+=[^&]*", "", url).rstrip("?&")


def parse_list(markdown: str, category: str, today: date | None = None) -> list[dict]:
    """Rows of a Jobright README table as dicts."""
    rows: list[dict] = []
    company = ""
    for line in markdown.splitlines():
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 5 or set(cells[0]) <= {"-", " "} or cells[0].lower() == "company":
            continue
        company_link = _LINK.search(cells[0])
        if company_link:
            company = company_link.group(1).strip()
        elif "↳" not in cells[0]:
            company = cells[0].strip("* ").strip()
        title_link = _LINK.search(cells[1])
        if not (title_link and company):
            continue
        rows.append(
            {
                "company": company,
                "title": title_link.group(1).strip(),
                "url": _clean_link(title_link.group(2).strip()),
                "location": cells[2],
                "work_model": cells[3],
                "posted_date": _posted_date(cells[4], today),
                "category": category,
            }
        )
    return rows


class JobrightAdapter(JobSourceAdapter):
    single_query = True

    def __init__(self, *, location: str | None = None, remote: bool = False) -> None:
        self.location = location
        self.remote = remote

    async def _markdown(self, repo: str) -> str:
        cached = _list_cache.get(repo)
        if cached and time.time() - cached[0] < _CACHE_TTL_SECONDS:
            return cached[1]
        try:
            text = await asyncio.to_thread(_fetch_text, _RAW.format(repo=repo))
        except Exception:
            logger.warning("Jobright list fetch failed: %s", repo, exc_info=True)
            return cached[1] if cached else ""
        _list_cache[repo] = (time.time(), text)
        return text

    async def search(self, query: str, max_results: int = 20) -> list[RawJobData]:
        terms = query_terms(query)
        pages = await asyncio.gather(*(self._markdown(repo) for repo, _ in LISTS))
        results: list[RawJobData] = []
        seen: set[str] = set()
        for (_, category), markdown in zip(LISTS, pages):
            for row in parse_list(markdown, category):
                if row["url"] in seen:
                    continue
                if not matches_query(terms, row["title"], row["category"]):
                    continue
                places = [row["location"]]
                if row["work_model"].lower() == "remote":
                    places.append("Remote")
                if not matches_location(places, self.location, self.remote):
                    continue
                seen.add(row["url"])
                description = " · ".join(
                    part for part in [row["category"], row["work_model"], f"posted {row['posted_date']}" if row["posted_date"] else ""] if part
                )
                results.append(
                    RawJobData(
                        title=row["title"],
                        company=row["company"],
                        location=row["location"] or "Unspecified",
                        description=f"{description}\nSource: Jobright job list",
                        source_url=row["url"],
                        source="jobright",
                        posted_date=row["posted_date"],
                    )
                )
        results.sort(key=lambda job: job.posted_date or "", reverse=True)
        return results[:max_results]
