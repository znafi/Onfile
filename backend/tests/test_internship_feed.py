import asyncio
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.db.database import get_db
from app.db.schema import init_db
from app.engines.discovery import orchestrator
from app.engines.discovery.adapters import internship_feed
from app.engines.discovery.adapters.internship_feed import (
    InternshipFeedAdapter,
    filter_listings,
    matches_location,
    matches_query,
    query_terms,
)


def _listing(title, company, locations, *, term="Summer 2027", category="Software", posted=1797000000, active=True, visible=True, url=None):
    return {
        "title": title,
        "company_name": company,
        "locations": locations,
        "terms": [term],
        "category": category,
        "date_posted": posted,
        "active": active,
        "is_visible": visible,
        "url": url or f"https://example.com/{company}/{title}".replace(" ", "-"),
        "sponsorship": "Other",
    }


LISTINGS = [
    _listing("Software Developer Intern", "Mirego", ["Montreal, QC, Canada"], posted=1797800000),
    _listing("Front-End Developer Intern", "McGill University", ["Québec City, QC, Canada"], posted=1797700000),
    _listing("Avionics Intern", "Canada Rocket Company", ["Toronto, ON, Canada"], category="Hardware"),
    _listing("Software Engineering Intern", "ATCO", ["Edmonton, AB, Canada"], posted=1797900000),
    _listing("Software Engineer Intern", "Stripe", ["Remote in USA"]),
    _listing("Software Engineer Intern", "Closed Co", ["Toronto, ON, Canada"], active=False),
    _listing("Software Engineer Intern", "Hidden Co", ["Toronto, ON, Canada"], visible=False),
    _listing("Software Engineer Intern", "Last Year Co", ["Toronto, ON, Canada"], term="Summer 2026"),
    _listing("AI & Data Scientist Intern", "Royal Bank of Canada", ["Toronto, ON, Canada"], category="AI/ML/Data"),
    _listing("Software Engineer Intern", "Shopify", ["Remote in Canada"]),
]


def test_query_terms_drop_posting_words():
    assert query_terms("Software Engineer Intern, Summer 2027 co-op") == ["software", "engineer"]


def test_query_matches_synonyms_in_title():
    terms = query_terms("software engineer intern")
    assert matches_query(terms, "Software Developer Intern", "Software")
    assert matches_query(terms, "Junior Software Development Engineer Intern", "Software")
    assert not matches_query(terms, "Avionics Engineer Intern", "Hardware")
    assert matches_query(query_terms("frontend"), "Front-End Developer Intern", "Software")


def test_location_rules():
    assert matches_location(["Toronto, ON, Canada"], "Canada", False)
    assert matches_location(["Remote in Canada"], "Canada", False)
    assert not matches_location(["New York, NY"], "Canada", False)
    assert matches_location(["Edmonton, AB, Canada"], "Edmonton AB", False)
    assert matches_location(["Calgary, AB, Canada"], "Alberta", False)
    assert not matches_location(["Toronto, ON, Canada"], "Alberta", False)
    assert matches_location(["Remote in USA"], "Edmonton", True)
    assert matches_location(["Toronto, ON, Canada"], "", True)
    assert not matches_location(["Toronto, ON, Canada"], "remote", False)
    assert matches_location(["Toronto, ON, Canada"], "", False)


def test_filter_keeps_open_current_term_matches_newest_first():
    kept = filter_listings(LISTINGS, "software engineer", location="Canada")
    assert [item["company_name"] for item in kept] == ["ATCO", "Mirego", "McGill University", "Shopify"]


def test_adapter_returns_raw_jobs(monkeypatch):
    monkeypatch.setattr(internship_feed, "_fetch_listings", lambda url: LISTINGS)
    internship_feed._feed_cache.clear()
    adapter = InternshipFeedAdapter(location="Alberta")
    jobs = asyncio.run(adapter.search("software engineer intern"))
    assert len(jobs) == 1
    job = jobs[0]
    assert (job.company, job.source, job.location) == ("ATCO", "internships", "Edmonton, AB, Canada")
    assert job.posted_date and job.posted_date.startswith("2026-")
    assert "Summer 2027" in job.description


def test_feed_failure_returns_nothing(monkeypatch):
    def boom(url):
        raise OSError("offline")

    monkeypatch.setattr(internship_feed, "_fetch_listings", boom)
    internship_feed._feed_cache.clear()
    assert asyncio.run(InternshipFeedAdapter().search("software")) == []


def test_discovery_run_stores_feed_jobs(tmp_path, monkeypatch):
    monkeypatch.setattr(internship_feed, "_fetch_listings", lambda url: LISTINGS)
    internship_feed._feed_cache.clear()
    db_path = tmp_path / "test.db"
    init_db(db_path)
    conn = get_db(db_path)
    try:
        result = asyncio.run(
            orchestrator.run_discovery(conn, sources=["internships"], query="software engineer intern", location="Canada")
        )
        assert result["status"] == "completed"
        rows = conn.execute("SELECT company, source, posted_date FROM jobs").fetchall()
        assert {row["company"] for row in rows} == {"ATCO", "Mirego", "McGill University", "Shopify"}
        assert {row["source"] for row in rows} == {"internships"}
    finally:
        conn.close()


def test_dedup_compares_titles_within_one_company_only():
    from app.engines.discovery.deduplicator import deduplicate_jobs

    jobs = [
        {"id": "1", "title": "Software Engineer Intern", "company": "Mastercard"},
        {"id": "2", "title": "Software Engineer Intern", "company": "DoorDash"},
        {"id": "3", "title": "Software Engineer Intern ", "company": "DoorDash"},
        {"id": "4", "title": "Software Developer Co-op Intern", "company": "BMO"},
    ]
    kept = deduplicate_jobs(jobs, set(), [("Software Developer Co-op Intern", "BMO")])
    assert [job["id"] for job in kept] == ["1", "2"]
