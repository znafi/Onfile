import asyncio
import sys
from datetime import date
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.db.database import get_db
from app.db.schema import init_db
from app.engines.discovery import orchestrator
from app.engines.discovery.adapters import company_boards, internship_feed, job_apis, jobright
from app.engines.discovery.adapters.internship_feed import country_code, is_internship_title

JOBRIGHT_MD = """
# Daily Intern Jobs

| Company | Job Title | Location | Work Model | Date Posted |
| ----- | --------- |  --------- | ---- | ------- |
| **[IBM](http://www.ibm.com)** | **[Intern Quality Engineer – Software Testing – 2027](https://jobright.ai/jobs/info/aaa?utm_campaign=1079&utm_source=git)** | Bedford, NS, Canada | On Site | Dec 21 |
| **[Precision Drilling](http://pd.com)** | **[Software Engineering Intern](https://jobright.ai/jobs/info/bbb?utm_campaign=1079&utm_source=git)** | Nisku, Alberta, Canada | On Site | Dec 20 |
| ↳ | **[SAP Development - Intern](https://jobright.ai/jobs/info/ccc?utm_source=git)** | Calgary, AB, Canada | Hybrid | Dec 20 |
| **[Tesla](https://www.tesla.com)** | **[Internship, Software Engineer (Summer 2027)](https://jobright.ai/jobs/info/ddd)** | Palo Alto, CA, United States | Remote | Jan 3 |
"""


def test_jobright_table_parsing():
    rows = jobright.parse_list(JOBRIGHT_MD, "Software Engineering", today=date(2026, 12, 21))
    assert [row["company"] for row in rows] == ["IBM", "Precision Drilling", "Precision Drilling", "Tesla"]
    assert rows[0]["url"] == "https://jobright.ai/jobs/info/aaa"
    assert rows[0]["posted_date"] == "2026-12-21"
    # "Jan 3" seen in December is last January, not next month.
    assert rows[3]["posted_date"] == "2026-01-03"


def test_jobright_adapter_filters_by_location(monkeypatch):
    monkeypatch.setattr(jobright, "_fetch_text", lambda url: JOBRIGHT_MD if "Software" in url else "")
    jobright._list_cache.clear()
    alberta = asyncio.run(jobright.JobrightAdapter(location="Alberta").search("software", 50))
    assert [job.title for job in alberta] == ["Software Engineering Intern", "SAP Development - Intern"]
    assert {job.source for job in alberta} == {"jobright"}
    canada = asyncio.run(jobright.JobrightAdapter(location="Canada").search("software", 50))
    assert len(canada) == 3


def test_helpers():
    assert [country_code(x) for x in ["Canada", "Edmonton AB", "Toronto", "Seattle, WA", ""]] == ["ca", "ca", "ca", "us", "us"]
    assert is_internship_title("Software Developer Co-op")
    assert not is_internship_title("International Sales Lead")


def test_board_from_url():
    cases = {
        "https://jobs.lever.co/mirego/123-abc": ("lever", "mirego"),
        "https://job-boards.greenhouse.io/orennia/jobs/55": ("greenhouse", "orennia"),
        "https://boards.greenhouse.io/embed/job_app?for=stripe&token=9": ("greenhouse", "stripe"),
        "https://jobs.ashbyhq.com/Superhuman%20Platform%20Inc/abc": ("ashby", "Superhuman Platform Inc"),
        "https://jobs.smartrecruiters.com/Klick1/744000": ("smartrecruiters", "Klick1"),
        "https://rbc.wd3.myworkdayjobs.com/en-US/RBC/job/1": None,
    }
    for url, expected in cases.items():
        assert company_boards.board_from_url(url) == expected


FEED = [
    {"url": "https://jobs.lever.co/mirego/1", "company_name": "Mirego", "locations": ["Montreal, QC, Canada"], "date_posted": 20},
    {"url": "https://jobs.ashbyhq.com/ramp/2", "company_name": "Ramp", "locations": ["New York, NY"], "date_posted": 30},
    {"url": "https://job-boards.greenhouse.io/orennia/3", "company_name": "Orennia", "locations": ["Calgary, AB, Canada"], "date_posted": 10},
    {"url": "https://rbc.wd3.myworkdayjobs.com/x", "company_name": "RBC", "locations": ["Toronto, ON, Canada"], "date_posted": 40},
]


def test_boards_put_local_companies_first():
    boards = company_boards.boards_from_listings(FEED, "Canada", False)
    assert boards == [("lever", "mirego", "Mirego"), ("greenhouse", "orennia", "Orennia"), ("ashby", "ramp", "Ramp")]


BOARD_PAYLOADS = {
    "boards-api.greenhouse.io": {"jobs": [
        {"title": "Software Developer Intern", "absolute_url": "https://gh/1", "location": {"name": "Calgary, AB, Canada"},
         "content": "&lt;p&gt;Build things&lt;/p&gt;", "first_published": "2026-12-19T10:00:00-05:00"},
        {"title": "Senior Software Engineer", "absolute_url": "https://gh/2", "location": {"name": "Calgary, AB, Canada"}, "content": ""},
    ]},
    "api.lever.co": [
        {"text": "Software Engineering Co-op", "hostedUrl": "https://lv/1", "categories": {"location": "Montreal, QC, Canada"},
         "descriptionPlain": "Ship features", "createdAt": 1797800000000, "workplaceType": "hybrid"},
        {"text": "Marketing Intern", "hostedUrl": "https://lv/2", "categories": {"location": "Montreal, QC, Canada"}, "createdAt": 1797800000000},
    ],
    "api.ashbyhq.com": {"jobs": [
        {"title": "Software Engineer Intern", "jobUrl": "https://ab/1", "location": "New York, NY", "isRemote": False,
         "descriptionPlain": "x", "publishedAt": "2026-12-18T00:00:00Z", "isListed": True},
        {"title": "Backend Engineer Intern", "jobUrl": "https://ab/2", "location": "Remote", "isRemote": True, "publishedAt": "2026-12-17T00:00:00Z"},
    ]},
    "api.smartrecruiters.com": {"content": [
        {"id": "744", "name": "Software Developer Student", "location": {"city": "Toronto", "region": "ON", "country": "ca"}, "releasedDate": "2026-12-16T00:00:00.000Z"},
    ]},
}


def _fake_board_json(url):
    for host, payload in BOARD_PAYLOADS.items():
        if host in url:
            return payload
    raise OSError("unexpected url")


def test_company_boards_adapter(monkeypatch):
    feed = FEED + [{"url": "https://jobs.smartrecruiters.com/Klick1/9", "company_name": "Klick", "locations": ["Toronto, ON, Canada"], "date_posted": 5}]
    monkeypatch.setattr(internship_feed, "_fetch_listings", lambda url: feed)
    monkeypatch.setattr(company_boards, "_get_json", _fake_board_json)
    monkeypatch.setattr(company_boards, "_extra_boards", lambda: [])
    internship_feed._feed_cache.clear()
    company_boards._board_cache.clear()

    jobs = asyncio.run(company_boards.CompanyBoardsAdapter(location="Canada").search("software", 50))
    found = {(job.company, job.title, job.source) for job in jobs}
    assert found == {
        ("Orennia", "Software Developer Intern", "greenhouse"),
        ("Mirego", "Software Engineering Co-op", "lever"),
        ("Klick", "Software Developer Student", "smartrecruiters"),
    }
    orennia = next(job for job in jobs if job.company == "Orennia")
    assert orennia.description == "Build things" and orennia.posted_date == "2026-12-19"
    klick = next(job for job in jobs if job.company == "Klick")
    assert klick.source_url == "https://jobs.smartrecruiters.com/Klick1/744" and "Canada" in klick.location

    company_boards._board_cache.clear()
    with_remote = asyncio.run(company_boards.CompanyBoardsAdapter(location="Canada", remote=True).search("software", 50))
    assert ("Ramp", "Backend Engineer Intern") in {(job.company, job.title) for job in with_remote}

    company_boards._board_cache.clear()
    everything = asyncio.run(
        company_boards.CompanyBoardsAdapter(location="Canada", internships_only=False).search("software", 50)
    )
    assert "Senior Software Engineer" in {job.title for job in everything}


JSEARCH_PAYLOAD = {"data": [
    {"job_title": "Software Engineer Intern", "employer_name": "Jobber", "job_location": "Edmonton, AB",
     "job_description": "Work on the app", "job_apply_link": "https://www.linkedin.com/jobs/view/1", "job_publisher": "LinkedIn",
     "job_posted_at_datetime_utc": "2026-12-20T00:00:00.000Z", "job_employment_type": "Internship", "job_is_remote": False},
    {"job_title": "Staff Software Engineer", "employer_name": "Jobber", "job_location": "Edmonton, AB",
     "job_apply_link": "https://ca.indeed.com/viewjob?jk=2", "job_publisher": "Indeed", "job_employment_type": "Full-time"},
    {"job_title": "Marketing Intern", "employer_name": "X", "job_location": "Edmonton, AB", "job_apply_link": "https://x/3"},
]}

ADZUNA_PAYLOAD = {"results": [
    {"title": "<strong>Software</strong> Developer Intern", "company": {"display_name": "ATB Financial"},
     "location": {"display_name": "Edmonton, Alberta"}, "description": "Join the team", "redirect_url": "https://adzuna/1",
     "created": "2026-12-15T09:00:00Z"},
    {"title": "Software Architect", "company": {"display_name": "Y"}, "location": {"display_name": "Calgary"}, "redirect_url": "https://adzuna/2"},
]}


def test_parse_jsearch_and_adzuna():
    jobs = job_apis.parse_jsearch(JSEARCH_PAYLOAD, ["software"], True)
    assert [(job.company, job.title, job.source) for job in jobs] == [("Jobber", "Software Engineer Intern", "google_jobs")]
    assert "via LinkedIn" in jobs[0].description and jobs[0].posted_date == "2026-12-20"
    assert len(job_apis.parse_jsearch(JSEARCH_PAYLOAD, ["software"], False)) == 2

    ads = job_apis.parse_adzuna(ADZUNA_PAYLOAD, ["software"], True)
    assert [(job.company, job.title, job.location) for job in ads] == [("ATB Financial", "Software Developer Intern", "Edmonton, Alberta")]


def test_key_sources_are_off_without_keys(monkeypatch):
    for name in ("JSEARCH_API_KEY", "ADZUNA_APP_ID", "ADZUNA_APP_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(job_apis, "_get_json", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no request without a key")))
    assert asyncio.run(job_apis.JSearchAdapter(location="Canada").search("software")) == []
    assert asyncio.run(job_apis.AdzunaAdapter(location="Canada").search("software")) == []
    enabled = {item["id"]: item["enabled"] for item in orchestrator.describe_sources()}
    assert enabled == {"internships": True, "jobright": True, "careers": True, "google_jobs": False, "adzuna": False}


def test_jsearch_request_and_adzuna_request(monkeypatch):
    monkeypatch.setenv("JSEARCH_API_KEY", "k")
    monkeypatch.setenv("ADZUNA_APP_ID", "id")
    monkeypatch.setenv("ADZUNA_APP_KEY", "key")
    calls = []

    def fake(url, headers=None):
        calls.append((url, headers))
        return JSEARCH_PAYLOAD if "jsearch" in url else ADZUNA_PAYLOAD

    monkeypatch.setattr(job_apis, "_get_json", fake)
    assert len(asyncio.run(job_apis.JSearchAdapter(location="Edmonton AB").search("Software"))) == 1
    assert len(asyncio.run(job_apis.AdzunaAdapter(location="Canada").search("Software"))) == 1
    jsearch_url, jsearch_headers = calls[0]
    assert "query=Software+intern+jobs+in+Edmonton+AB" in jsearch_url and "country=ca" in jsearch_url
    assert jsearch_headers == {"x-api-key": "k"}
    adzuna_url = calls[1][0]
    assert "/jobs/ca/search/1?" in adzuna_url and "what=Software+intern" in adzuna_url and "where=" not in adzuna_url


def test_search_combines_sources_and_survives_a_failing_one(tmp_path, monkeypatch):
    feed = [
        {"title": "Software Engineering Intern", "company_name": "Precision Drilling Corporation", "locations": ["Nisku, AB, Canada"],
         "terms": ["Summer 2027"], "category": "Software", "date_posted": 1797900000, "active": True, "is_visible": True,
         "url": "https://jobs.lever.co/precisiondrilling/1"},
    ]
    monkeypatch.setattr(internship_feed, "_fetch_listings", lambda url: feed)
    monkeypatch.setattr(jobright, "_fetch_text", lambda url: JOBRIGHT_MD if "Software" in url else "")
    monkeypatch.setattr(company_boards, "_get_json", lambda url: (_ for _ in ()).throw(OSError("offline")))
    monkeypatch.setattr(company_boards, "_extra_boards", lambda: [])
    monkeypatch.setenv("JSEARCH_API_KEY", "k")
    monkeypatch.setattr(job_apis, "_get_json", lambda url, headers=None: JSEARCH_PAYLOAD)
    for cache in (internship_feed._feed_cache, jobright._list_cache, company_boards._board_cache):
        cache.clear()

    db_path = tmp_path / "test.db"
    init_db(db_path)
    conn = get_db(db_path)
    try:
        result = asyncio.run(orchestrator.run_discovery(
            conn, sources=["internships", "jobright", "careers", "google_jobs"], query="software", location="Alberta"))
        assert result["status"] == "completed"
        rows = {(row["company"], row["title"], row["source"]) for row in conn.execute("SELECT company, title, source FROM jobs")}
        assert rows == {
            # Listed by both Simplify and Jobright under slightly different company names: kept once.
            ("Precision Drilling Corporation", "Software Engineering Intern", "internships"),
            ("Precision Drilling", "SAP Development - Intern", "jobright"),
            ("Jobber", "Software Engineer Intern", "google_jobs"),
        }
    finally:
        conn.close()
