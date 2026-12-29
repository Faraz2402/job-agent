from datetime import date
from pathlib import Path

import yaml

from job_agent.ats_urls import discover_boards, parse_ats_url
from job_agent.filters import reject_reason
from job_agent.liveness import CLOSED, OPEN, UNKNOWN, check, classify_html
from job_agent.models import Job
from job_agent.normalize import company_title_key, normalize_url
from job_agent.run import select_new, todays_queries
from job_agent.scoring import min_years, prefilter
from job_agent.sheets import inbox_row, pick_linkcheck_rows, tracker_index, INBOX_HEADERS, next_free_row

CFG = yaml.safe_load((Path(__file__).parent.parent / "config.yaml").read_text())


# ---------- normalize ----------
def test_normalize_strips_tracking_but_keeps_job_id():
    a = normalize_url("https://www.wellsfargojobs.com/en/jobs/r-563376/x/?publisher=Linkedin&utm_source=joveo&jClickId=abc")
    b = normalize_url("https://wellsfargojobs.com/en/jobs/r-563376/x")
    assert a == b
    assert "jk=91de" in normalize_url("https://in.indeed.com/viewjob?jk=91de&from=serp")


def test_normalize_workday_language_segment():
    a = normalize_url("https://3m.wd1.myworkdayjobs.com/en-US/Search/job/X_R1")
    b = normalize_url("https://3m.wd1.myworkdayjobs.com/Search/job/X_R1?source=LinkedIn")
    assert a == b


def test_company_title_key():
    assert company_title_key("Mitsubishi UFJ (MUFG)", "Senior Analyst - BI") == \
        company_title_key("mitsubishi ufj mufg", "senior analyst bi")


# ---------- ATS URL parsing ----------
def test_parse_workday():
    r = parse_ats_url("https://iff.wd5.myworkdayjobs.com/en-US/IFF_Careers/job/Hyderabad-GBS-India/Governance-Analyst---Procurement_R22011-1?source=LinkedIn")
    assert r.kind == "workday"
    assert r.workday.host == "iff.wd5.myworkdayjobs.com"
    assert r.workday.site == "IFF_Careers"
    assert r.workday.api_base == "https://iff.wd5.myworkdayjobs.com/wday/cxs/iff/IFF_Careers"
    assert r.workday_path == "/job/Hyderabad-GBS-India/Governance-Analyst---Procurement_R22011-1"


def test_parse_other_ats():
    assert parse_ats_url("https://boards.greenhouse.io/acme/jobs/12345").job_id == "12345"
    assert parse_ats_url("https://job-boards.greenhouse.io/acme?gh_jid=999").job_id == "999"
    lv = parse_ats_url("https://jobs.lever.co/zycus/abc-def")
    assert (lv.kind, lv.board, lv.job_id) == ("lever", "zycus", "abc-def")
    ash = parse_ats_url("https://jobs.ashbyhq.com/PAR%20Technology/5daaa961-a0bb-43a8-93bc-7f6a4ebe71db")
    assert ash.kind == "ashby" and ash.board == "PAR Technology"
    sr = parse_ats_url("https://jobs.smartrecruiters.com/EnviriCorporation/744000152830149?ref=Simplify")
    assert (sr.board, sr.job_id) == ("EnviriCorporation", "744000152830149")
    assert parse_ats_url("https://careers.amgen.com/en/job/x") is None


def test_discover_boards_dedupes():
    b = discover_boards([
        "https://3m.wd1.myworkdayjobs.com/en-US/Search/job/A_1",
        "https://3m.wd1.myworkdayjobs.com/Search/job/B_2",
        "https://jobs.lever.co/zycus/1",
        "https://example.com/job",
    ])
    assert len(b["workday"]) == 1 and b["lever"] == {"zycus"}


# ---------- filters ----------
def _job(**kw):
    base = dict(source="t", company="BASF", title="Procurement Analyst", location="Hyderabad, India")
    base.update(kw)
    return Job(**base)


def test_filters():
    assert reject_reason(_job(), CFG) is None
    assert reject_reason(_job(company="ABC Staffing Pvt Ltd"), CFG) is None   # agencies kept
    assert reject_reason(_job(company="Indeed"), CFG) is None                 # nothing blocked
    assert "not a target role" in reject_reason(_job(title="Marketing Executive"), CFG)
    assert "excluded" in reject_reason(_job(title="Procurement Intern"), CFG)
    assert "location" in reject_reason(_job(location="Houston, TX"), CFG)
    assert reject_reason(_job(location="Houston, TX", remote=True), CFG) is None
    assert reject_reason(_job(location=""), CFG) is None
    assert "closed" in reject_reason(_job(live="closed"), CFG)


def test_uae_postings_need_an_open_work_permit():
    uae = dict(location="Dubai, Dubai, United Arab Emirates")
    ok = "Procurement analyst. Company-sponsored employment visa and work permit."
    assert reject_reason(_job(**uae, description=ok), CFG) is None
    assert reject_reason(_job(**uae, description="Arabic is an advantage. Visa provided."), CFG) is None
    assert reject_reason(_job(location="Abu Dhabi, United Arab Emirates"), CFG) is None
    for title, desc in [
        ("Procurement Analyst (UAE Nationals only)", ""),
        ("Procurement Analyst - UAE National", "This role is open to UAE Nationals."),
        ("Procurement Analyst", "Candidates must hold a valid UAE self-sponsored visa."),
        ("Procurement Analyst", "Visa sponsorship will not be provided by the company."),
        ("Procurement Analyst", "We do not provide visa for this position."),
        ("Procurement Analyst", "Must be on husband visa."),
    ]:
        why = reject_reason(_job(**uae, title=title, description=desc), CFG)
        assert why and "visa-needing" in why, (title, desc)
    ok = "Open to UAE nationals and expats."
    assert reject_reason(_job(**uae, description=ok), CFG) is None
    assert "visa-needing" in reject_reason(_job(**uae, title="Procurement Analyst - UAE National"), CFG)
    # The check never touches India postings.
    assert reject_reason(_job(description="Visa sponsorship will not be provided."), CFG) is None
    assert "location" in reject_reason(_job(location="Sharjah, United Arab Emirates"), CFG)


# ---------- scoring ----------
def test_prefilter_rewards_fit_and_penalises_mismatch():
    good = _job(title="Senior Procurement Analyst",
                description="Spend analysis in Power BI with DAX, SAP Ariba and NetSuite. 5+ years experience. P2P, vendor master.")
    bad = _job(title="Procurement Associate",
               description="Python and Tableau. Manage a team. 12+ years experience.")
    gs, gm = prefilter(good)
    bs, _ = prefilter(bad)
    assert gs >= 75 and "power bi" in gm
    assert bs < 40


def test_min_years():
    assert min_years("Requires 5-7 years of experience") == 5
    assert min_years("10+ years in procurement") == 10
    assert min_years("no number here") is None


# ---------- liveness ----------
def test_classify_html():
    body = "<html>" + ("Responsibilities and qualifications. Experience. Apply now. " * 30) + "</html>"
    assert classify_html(200, body)[0] == OPEN
    assert classify_html(404, "")[0] == CLOSED
    assert classify_html(200, body + " This job is no longer available ")[0] == CLOSED
    assert classify_html(200, "<div id=root></div><script>x</script>")[0] == UNKNOWN
    assert classify_html(403, "")[0] == UNKNOWN


class _Resp:
    def __init__(self, code, payload=None, text="", url=""):
        self.status_code, self._p, self.text, self.url = code, payload, text, url

    def json(self):
        return self._p


class _Session:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def get(self, url, **kw):
        self.calls.append(url)
        for prefix, resp in self.routes.items():
            if url.startswith(prefix):
                return resp
        return _Resp(500)

    post = get


def test_liveness_uses_workday_api():
    url = "https://3m.wd1.myworkdayjobs.com/en-US/Search/job/Bengaluru/Analyst_R1"
    s = _Session({"https://3m.wd1.myworkdayjobs.com/wday/cxs/3m/Search/job/": _Resp(404)})
    assert check(s, url)[0] == CLOSED
    s = _Session({"https://3m.wd1.myworkdayjobs.com/wday/cxs/3m/Search/job/":
                  _Resp(200, {"jobPostingInfo": {"title": "x", "canApply": True}})})
    assert check(s, url)[0] == OPEN


def test_liveness_linkedin_is_unknown_without_network():
    s = _Session({})
    assert check(s, "https://www.linkedin.com/jobs/view/123")[0] == UNKNOWN
    assert s.calls == []


# ---------- sheets helpers ----------
TRACKER = [
    ["Company", "Title", "Status"] + [""] * 7 + ["Job Posting Link"] + [""] * 13 + ["Job Link Status", "Link Checked On"],
    ["3M", "Analytics Manager", "Applied"] + [""] * 7 + ["https://3m.wd1.myworkdayjobs.com/en-US/Search/job/A_1"] + [""] * 13 + ["Active", "23-Nov-2026"],
    ["Qnity", "Senior Procurement Analyst", "Rejected"] + [""] * 7 + ["https://careers.qnity.com/x"] + [""] * 15,
    ["NTT Data", "Senior BI Analyst", "Applied"] + [""] * 7 + ["https://ntt.wd501.myworkdayjobs.com/External/job/B_2"] + [""] * 13 + ["Active", "10-Nov-2026"],
    ["PwC", "Senior Consultant", "Applied"] + [""] * 7 + ["https://pwc.in/x"],
]


def test_tracker_index():
    urls, cts, raw = tracker_index(TRACKER)
    assert normalize_url("https://3m.wd1.myworkdayjobs.com/Search/job/A_1") in urls
    assert company_title_key("Qnity", "Senior Procurement Analyst") in cts
    assert len(raw) == 4


def test_pick_linkcheck_rows():
    rows = pick_linkcheck_rows(TRACKER, date(2026, 11, 24), 3, ["Rejected", "Offer", "Dropped"], 10)
    # 3M checked yesterday -> skip; Qnity rejected -> skip; PwC never checked first, then NTT
    assert [r[0] for r in rows] == [5, 4]
    assert rows[0][1] == "PwC"


def test_inbox_row_shape():
    j = _job(description="x" * 30000)
    row = inbox_row(j, date(2026, 11, 24))
    assert len(row) == len(INBOX_HEADERS)
    assert row[1] == "24-Nov-2026" and row[14] == "New"
    assert len(row[13]) == 20000


# ---------- selection pipeline ----------
def test_select_new_dedupes_against_tracker_and_within_batch():
    urls, cts, _ = tracker_index(TRACKER)
    s = _Session({})
    desc = "Power BI spend analytics SAP Ariba NetSuite vendor master 5 years"
    jobs = [
        _job(company="Qnity", title="Senior Procurement Analyst", url="https://a.com/1", description=desc, live="open"),
        _job(company="BASF", title="Procurement Analyst", url="https://a.com/2", description=desc, live="open"),
        _job(company="BASF", title="Procurement Analyst", url="https://b.com/2", apply_url="https://basf.jobs/2", description=desc, live="open"),
        _job(company="ABC Staffing", title="Procurement Analyst", url="https://a.com/3", description=desc, live="open"),
    ]
    kept, stats = select_new(jobs, urls, cts, set(), CFG, s, check_live=False)
    by_co = {k.company: k for k in kept}
    assert set(by_co) == {"BASF", "ABC Staffing"}                 # agency kept...
    assert by_co["BASF"].apply_url == "https://basf.jobs/2"
    assert by_co["ABC Staffing"].matched[0].startswith("agency")  # ...but tagged
    assert stats["dupes"] == 1 and stats["rejected"] == 0


def test_queries_rotate():
    from datetime import datetime
    q_mon, intl = todays_queries(CFG, datetime(2026, 11, 23))   # Monday
    q_thu, _ = todays_queries(CFG, datetime(2026, 11, 26))      # Thursday
    assert q_mon == q_thu and len(q_mon) == 12                   # every title, every day
    assert "procurement analyst" in q_mon and "senior data analyst" not in q_mon and intl == []
    _, intl_sun = todays_queries(CFG, datetime(2026, 11, 29))   # Sunday
    assert any(loc == "Singapore" for _, loc, _ in intl_sun)
    uae = CFG["search"]["daily_markets"][0]                      # UAE: every day
    assert uae["locations"] == ["Dubai", "Abu Dhabi"] and "procurement specialist" in uae["queries"]


# ---------- board registry ----------
from job_agent import registry


def test_registry_grows_and_dedupes():
    rows = []
    n = registry.add_discovered(rows, [
        ("https://3m.wd1.myworkdayjobs.com/en-US/Search/job/A_1", "3M"),
        ("https://3m.wd1.myworkdayjobs.com/Search/job/B_2", "3M"),          # same board
        ("https://jobs.smartrecruiters.com/EnviriCorporation/744000152830149", "Enviri"),
        ("https://jobs.lever.co/jobgether/abc", "Jobgether"),              # blocked
        ("https://www.linkedin.com/jobs/view/1", "X"),                     # not a board
    ], "linkedin", "24-Nov-2026", {"jobgether"})
    assert n == 2 and len(rows) == 2
    assert registry.add_discovered(rows, [("https://3m.wd1.myworkdayjobs.com/Search", "")],
                                   "tracker", "25-Nov-2026", set()) == 0


def test_registry_rotation_and_failures():
    rows = registry.rows_from_values(registry.rows_to_values([
        {"Kind": "lever", "Board": "a", "Last Searched": "23-Nov-2026", "Active": "Yes", "Fails": 0},
        {"Kind": "lever", "Board": "b", "Last Searched": "", "Active": "Yes", "Fails": 0},
        {"Kind": "lever", "Board": "c", "Last Searched": "20-Nov-2026", "Active": "Yes", "Fails": 0},
        {"Kind": "lever", "Board": "d", "Last Searched": "", "Active": "No", "Fails": 3},
    ]))
    due = registry.pick_due(rows, 2)
    assert [r["Board"] for r in due] == ["b", "c"]       # never-searched, then oldest
    r = rows[0]
    for _ in range(3):
        registry.record_result(r, "24-Nov-2026", None)
    assert r["Active"] == "No" and r["Fails"] == 3
    registry.record_result(r, "25-Nov-2026", 4)
    assert r["Active"] == "Yes" and r["Fails"] == 0 and r["Jobs Last Run"] == 4


def test_workable_url():
    w = parse_ats_url("https://apply.workable.com/proarch/j/ABC123DEF/")
    assert (w.kind, w.board, w.job_id) == ("workable", "proarch", "ABC123DEF")


def test_agencies_kept_and_tagged():
    from job_agent.filters import agency_tag
    j = _job(company="Some Co", description="This position is listed on behalf of a partner company.")
    assert reject_reason(j, CFG) is None and "unnamed client" in agency_tag(j, CFG)
    assert "randstad" in agency_tag(_job(company="Randstad Enterprise"), CFG)
    assert agency_tag(_job(company="Genpact"), CFG) is None


def test_collect_registry_records_results():
    from job_agent.sources import ats as ats_src
    rows = [{"Kind": "lever", "Board": "keyloop", "Company": "Keyloop", "Fails": 0, "Active": "Yes"},
            {"Kind": "greenhouse", "Board": "gone", "Company": "Gone", "Fails": 0, "Active": "Yes"}]
    s = _Session({
        "https://api.lever.co/v0/postings/keyloop": _Resp(200, [
            {"text": "Procurement Analyst", "hostedUrl": "https://jobs.lever.co/keyloop/1",
             "categories": {"location": "Hyderabad"}, "descriptionPlain": "Power BI"},
            {"text": "Software Engineer", "hostedUrl": "https://jobs.lever.co/keyloop/2", "categories": {}}]),
        "https://boards-api.greenhouse.io/v1/boards/gone": _Resp(404),
    })
    errs = []
    jobs = ats_src.collect_registry(s, rows, CFG, errs, "24-Nov-2026")
    assert len(jobs) == 1 and jobs[0].company == "Keyloop" and jobs[0].live == "open"
    assert rows[0]["Jobs Last Run"] == 1 and rows[1]["Fails"] == 1 and len(errs) == 1


def test_generic_ba_and_data_titles_rejected():
    for title in ("Senior Business Analyst", "Senior Data Analyst - Power BI", "Business Analyst - Salesforce"):
        assert reject_reason(_job(title=title), CFG) == "title not a target role"
    for title in ("Procurement Data Analyst", "Senior Business Analyst - Supply Chain", "Source to Pay Analyst"):
        assert reject_reason(_job(title=title), CFG) is None
    assert "excluded" in reject_reason(_job(title="Junior Procurement Analyst"), CFG)


def test_senior_associate_not_penalised():
    a = prefilter(_job(title="Senior Associate - Business Analyst", description="Power BI"))[0]
    b = prefilter(_job(title="Associate - Business Analyst", description="Power BI"))[0]
    assert a - b >= 10


# ---------- rate limiting ----------
class _DF:
    def __init__(self, rows): self.rows = rows
    def to_dict(self, _): return self.rows


def test_site_skipped_after_two_blocks(monkeypatch):
    import logging
    from job_agent.sources import jobspy_src
    monkeypatch.setattr(jobspy_src.time, "sleep", lambda *_: None)
    calls = {"linkedin": 0, "indeed": 0}

    def fake(**kw):
        site = kw["site_name"][0]
        calls[site] += 1
        if site == "linkedin":
            logging.getLogger("jobspy.linkedin").error("response status code 429 (blocked)")
            return _DF([])
        return _DF([{"site": "indeed", "title": "Procurement Analyst", "company": "X",
                     "job_url": f"https://in.indeed.com/viewjob?jk={calls[site]}"}])

    errs, stats = [], {}
    jobs = jobspy_src.search(["a", "b", "c"], ["Hyderabad", "India"], ["linkedin", "indeed"],
                             hours_old=30, results=30, country_indeed="India",
                             limits={"stop_site_after_blocks": 2}, errors=errs,
                             stats=stats, scrape=fake)
    assert calls["linkedin"] == 2 and calls["indeed"] == 6       # LinkedIn stopped, Indeed ran all
    assert stats["linkedin"]["blocked"] == 2 and len(jobs) == 6
    assert any("avoid a ban" in e for e in errs)


def test_workday_stops_after_rate_limits_without_penalty(monkeypatch):
    from job_agent.sources import ats as ats_src
    monkeypatch.setattr(ats_src.time, "sleep", lambda *_: None)
    import job_agent.http as h
    monkeypatch.setattr(h.time, "sleep", lambda *_: None)
    rows = [{"Kind": "workday", "Board": f"t{i}", "Host": f"t{i}.wd1.myworkdayjobs.com",
             "Site": "Ext", "Company": f"T{i}", "Fails": 0, "Active": "Yes"} for i in range(10)]
    s = _Session({"https://t": _Resp(429)})
    errs = []
    ats_src.collect_registry(s, rows, CFG, errs, "24-Nov-2026")
    assert all(r["Fails"] == 0 and r["Active"] == "Yes" for r in rows)   # not punished
    posts = [c for c in s.calls if c.endswith("/jobs")]
    assert len(posts) <= 6 * 2                                          # stopped after 6 boards in a row
    assert any("stopped Workday" in e for e in errs)


def test_pick_due_caps_workday_separately():
    rows = [{"Kind": "workday", "Board": f"w{i}", "Active": "Yes"} for i in range(30)] + \
           [{"Kind": "lever", "Board": f"l{i}", "Active": "Yes"} for i in range(10)]
    due = registry.pick_due(rows, 40, 15)
    assert sum(r["Kind"] == "workday" for r in due) == 15
    assert sum(r["Kind"] == "lever" for r in due) == 10


def test_next_free_row():
    assert next_free_row([]) == 2
    assert next_free_row(["Job Key"]) == 2
    assert next_free_row(["Job Key", "a", "b"]) == 4
    # blank cells inside the column do not move the anchor past the last value
    assert next_free_row(["Job Key", "a", "", "", "b", ""]) == 6


def test_rate_limited_board_moves_to_back_of_queue():
    from job_agent.registry import pick_due, record_rate_limited
    rows = [
        {"Kind": "workday", "Board": "a", "Active": "Yes", "First Seen": "24-Nov-2026", "Last Searched": ""},
        {"Kind": "workday", "Board": "b", "Active": "Yes", "First Seen": "24-Nov-2026", "Last Searched": ""},
        {"Kind": "workday", "Board": "c", "Active": "Yes", "First Seen": "24-Nov-2026", "Last Searched": "24-Nov-2026"},
    ]
    assert [r["Board"] for r in pick_due(rows, 40, 2)] == ["a", "b"]
    record_rate_limited(rows[0], "30-Nov-2026")
    assert rows[0].get("Fails") in (None, "", 0)
    assert [r["Board"] for r in pick_due(rows, 40, 2)] == ["b", "c"]


def test_apify_linkedin_maps_jobs_and_survives_failures(monkeypatch):
    from job_agent.sources import apify_src
    monkeypatch.setattr(apify_src.time, "sleep", lambda *_: None)

    class R:
        def __init__(self, code, data):
            self.status_code, self._d = code, data
        def json(self):
            return self._d

    item = {"title": "Vendor Management Analyst", "companyName": "HPE", "location": "Bengaluru, India",
            "url": "https://in.linkedin.com/jobs/view/vendor-management-analyst-at-hpe-4496351084",
            "applyUrl": "https://careers.hpe.com/job/1", "description": "d", "workType": "Hybrid",
            "postedTimeAgo": "1 hour ago"}

    class S:
        n = 0
        def post(self, url, params=None, json=None, timeout=None):
            S.n += 1
            return R(200, [item, {"title": ""}]) if S.n == 1 else R(500, {})

    errs, stats = [], {}
    jobs = apify_src.search(S(), "tok", ["procurement analyst"], ["Hyderabad", "India"],
                            errors=errs, stats=stats)
    assert len(jobs) == 1                      # empty-title item dropped
    j = jobs[0]
    assert j.source == "linkedin" and j.company == "HPE"
    assert j.url == "https://www.linkedin.com/jobs/view/4496351084"
    assert j.apply_url == "https://careers.hpe.com/job/1"
    assert len(errs) == 1 and stats["linkedin"]["failed"] == 1 and stats["linkedin"]["ok"] == 1


def test_workday_age_days():
    from job_agent.sources.ats import workday_age_days
    assert workday_age_days("Posted Today") == 0
    assert workday_age_days("Posted Yesterday") == 1
    assert workday_age_days("Posted 15 Days Ago") == 15
    assert workday_age_days("Posted 16 Days Ago") == 16
    assert workday_age_days("Posted 30+ Days Ago") == 30
    assert workday_age_days("") is None
    assert workday_age_days("something else") is None
