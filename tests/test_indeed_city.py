"""Indeed often sends a blank city for India; take it from formatted.long."""
from datetime import date

import pytest

from job_agent.models import Job
from job_agent.sheets import inbox_row

jobspy_indeed = pytest.importorskip("jobspy.indeed")


class Resp:
    def __init__(self, data, status=200):
        self.status_code, self._data = status, data

    def json(self):
        return self._data


def raw_job(city, formatted):
    loc = {"countryCode": "IN", "admin1Code": "KA", "city": city}
    if formatted is not None:
        loc["formatted"] = {"long": formatted}
    return {"key": "k1", "title": "Analyst", "sourceEmployerName": "Acme",
            "dateOnIndeed": 1_798_000_000_000, "description": {"html": "<p>x</p>"},
            "employer": None, "location": loc, "recruit": {"viewJobUrl": None},
            "attributes": [], "compensation": {"estimated": None, "baseSalary": None,
                                               "currencyCode": None}}


def run_search(monkeypatch, job, reject_formatted=False):
    """Run the real JobSpy Indeed scraper against a fake HTTP session."""
    sent = []

    class Session:
        def post(self, url, json=None, **kw):
            sent.append(json["query"])
            if reject_formatted and "formatted" in json["query"]:
                return Resp({"errors": [{"message": "unknown field"}]}, status=400)
            return Resp({"data": {"jobSearch": {
                "pageInfo": {"nextCursor": None}, "results": [{"job": job}]}}})

    monkeypatch.setattr(jobspy_indeed, "create_session", lambda *a, **k: Session())
    from jobspy import scrape_jobs
    from job_agent.sources import indeed_city
    indeed_city.apply()
    try:
        df = scrape_jobs(site_name=["indeed"], search_term="analyst", location="India",
                         results_wanted=1, country_indeed="India", verbose=0)
    finally:
        indeed_city.remove()
    return df.to_dict("records"), sent


def test_city_recovered_from_formatted_location(monkeypatch):
    rows, sent = run_search(monkeypatch, raw_job(None, "Bengaluru, Karnataka"))
    assert "formatted" in sent[0]
    assert rows[0]["location"] == "Bengaluru, KA, India"


def test_locality_prefix_is_not_taken_as_city(monkeypatch):
    rows, _ = run_search(monkeypatch, raw_job(None, "Mumbai Central, Mumbai, Maharashtra"))
    assert rows[0]["location"].startswith("Mumbai, ")


@pytest.mark.parametrize("formatted", [None, "Karnataka", "Karnataka, India", "India", "Remote"])
def test_no_city_is_never_invented(monkeypatch, formatted):
    rows, _ = run_search(monkeypatch, raw_job(None, formatted))
    assert rows[0]["location"] == "KA, India"


def test_indeed_still_works_if_the_new_field_is_rejected(monkeypatch):
    rows, sent = run_search(monkeypatch, raw_job(None, None), reject_formatted=True)
    assert len(rows) == 1
    assert "formatted" not in sent[-1]


@pytest.mark.parametrize("source,location,expected", [
    ("indeed", "Bengaluru, KA, India", "Bengaluru"),
    ("indeed", "KA, India", "KA, India"),
    ("indeed", "Remote, India", "Remote, India"),
    ("linkedin", "Pune, Maharashtra, India", "Pune, Maharashtra, India"),
])
def test_inbox_row_writes_city_only_for_indeed(source, location, expected):
    job = Job(source=source, company="Acme", title="Analyst", location=location,
              url="https://x.example/1")
    assert inbox_row(job, date(2026, 12, 24))[5] == expected
